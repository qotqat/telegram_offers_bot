"""Telethon listener: ingest deals from source channels into SQLite.

Run via `python listener.py` (see that file for CLI flags). The first run asks
for the listener account's phone number and login code; the session file then
persists so later starts are non-interactive.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from contextlib import nullcontext

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit

from telethon import TelegramClient, events
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl
from telethon.utils import get_inner_text, get_peer_id

from . import db, filters
from .amazon import fallback_by_title, lookup_by_asin, lookup_by_asins
from .config import Config
from .ingest import (
    BuildFailure, _clean_title_line, _truncate, build_offer, extract_title,
    make_content_hash, parse_pricing, pick_deal_url,
)
from .links import (
    affiliate_link, clean_url, extract_asin,
    is_amazon_link, post_urls,
    resolve_foreign_amazon_links,
)
from .media import CropSpec, ImageProcessError, process_image
from .models import SOURCE_TELEGRAM, Offer
from .products import ProductLookupError, fetch_product_title
from .runtime import notify_error
from .utils import hours_ago_iso, now_iso, sha256_text

log = logging.getLogger(__name__)


# If a foreign shortener/domain fails to resolve to Amazon, skip it for a while
# so one dead domain does not block catch-up on every poll.
FOREIGN_DOMAIN_COOLDOWN_SECONDS = 300.0
_foreign_domain_failures: dict[str, float] = {}


def _foreign_domain_host(url: str) -> str:
    try:
        return (urlsplit(clean_url(url)).hostname or "").lower()
    except ValueError:
        return ""


def _foreign_domain_cooled(url: str, now: float | None = None) -> bool:
    host = _foreign_domain_host(url)
    if not host:
        return False
    until = _foreign_domain_failures.get(host, 0.0)
    return until > (time.monotonic() if now is None else now)


Resolver = Callable[[str], Optional[str]]


@dataclass(slots=True)
class Source:
    """A resolved source channel plus the names used for brand replacement."""

    label: str
    entity: object
    names: tuple[str, ...] = ()
    usernames: tuple[str, ...] = ()


def collect_urls(message) -> list[str]:
    """URLs from text entities, caption entities, inline buttons and raw text."""
    urls: list[str] = []

    try:
        entity_pairs = list(message.get_entities_text())
    except (AttributeError, TypeError):
        entity_pairs = []

    # Captioned media keeps its entities in `media.caption_entities`, not in
    # `message.entities`; hidden links there are easy to miss.
    caption = getattr(message, "message", None) or ""
    caption_entities = getattr(getattr(message, "media", None), "caption_entities", None)
    if caption and caption_entities:
        try:
            entity_pairs.extend(
                zip(caption_entities, get_inner_text(caption, caption_entities))
            )
        except (AttributeError, TypeError):  # pragma: no cover - malformed entity
            pass

    for entity, entity_text in entity_pairs:
        if isinstance(entity, MessageEntityTextUrl) and entity.url:
            urls.append(entity.url)
        elif isinstance(entity, MessageEntityUrl):
            urls.append((entity_text or "").strip())

    markup = getattr(message, "reply_markup", None)
    for row in getattr(markup, "rows", None) or []:
        for button in getattr(row, "buttons", None) or []:
            url = getattr(button, "url", None)
            if not url:
                url = getattr(getattr(button, "type", None), "url", None)
            if url:
                urls.append(url)

    text = getattr(message, "message", None) or getattr(message, "text", None) or ""
    urls.extend(post_urls(text))

    cleaned: list[str] = []
    for url in urls:
        url = (url or "").strip().rstrip(".,;:!?)]}\u00bb\u201d'\"")
        if url and url not in cleaned:
            cleaned.append(url)
    return cleaned


_IMAGE_DOCUMENT_MIMES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
}
_DEFAULT_MAX_RAW_IMAGE_BYTES = 10 * 1024 * 1024


def has_image_media(message) -> bool:
    """True when the message carries a Telegram photo or an image document."""
    if getattr(message, "photo", None):
        return True
    doc = getattr(message, "document", None)
    if doc is not None:
        mime = (getattr(doc, "mime_type", None) or "").strip().lower()
        if mime in _IMAGE_DOCUMENT_MIMES:
            return True
    return False


async def download_photo(
    client: TelegramClient,
    message,
    media_dir: Path,
    max_bytes: int,
    content_hash: str,
    *,
    crop: CropSpec = CropSpec(),
    max_raw_bytes: int = _DEFAULT_MAX_RAW_IMAGE_BYTES,
) -> Optional[str]:
    """Download the message photo or image document, crop if configured, and cap by max_bytes."""
    file_info = getattr(message, "file", None)
    size = getattr(file_info, "size", None)
    if size is None:
        size = getattr(getattr(message, "document", None), "size", None)
    raw_limit = max(max_bytes, max_raw_bytes)
    if size and size > raw_limit:
        log.info("image skipped (%s bytes > raw limit %s)", size, raw_limit)
        return None

    media_dir.mkdir(parents=True, exist_ok=True)
    path = media_dir / f"{content_hash}.jpg"
    if path.exists():
        return str(path)

    tmp_download = media_dir / f"{content_hash}.download"
    try:
        result = await client.download_media(message, file=str(tmp_download))
    except Exception as exc:  # noqa: BLE001 - media is best-effort
        log.warning("image download failed: %s", exc)
        tmp_download.unlink(missing_ok=True)
        return None
    if not result:
        tmp_download.unlink(missing_ok=True)
        return None

    downloaded = Path(result)
    try:
        if downloaded.stat().st_size > raw_limit:
            downloaded.unlink(missing_ok=True)
            log.info("image skipped after download (larger than %s bytes)", raw_limit)
            return None
        await asyncio.to_thread(process_image, downloaded, max_bytes=max_bytes, crop=crop)
        if downloaded != path:
            downloaded.replace(path)
    except ImageProcessError as exc:
        downloaded.unlink(missing_ok=True)
        log.warning("image processing failed: %s", exc)
        return None
    except OSError:  # pragma: no cover - filesystem edge
        downloaded.unlink(missing_ok=True)
        return None
    return str(path)


async def process_message(
    client: TelegramClient,
    message,
    channel_label: str,
    *,
    conn,
    config: Config,
    source_names: Iterable[str] = (),
    source_usernames: Iterable[str] = (),
    resolver: Optional[Resolver] = None,
    title_fetcher: Optional[Callable[[str], str]] = None,
    lock: Optional[asyncio.Lock] = None,
) -> Optional[int]:
    """Serialize startup, polling and live ingestion before checking dedupe."""
    async with lock if lock is not None else nullcontext():
        return await _process_message(
            client, message, channel_label, conn=conn, config=config,
            source_names=source_names, source_usernames=source_usernames,
            resolver=resolver, title_fetcher=title_fetcher,
        )


async def _candidate_for_url(
    url: str,
    text: str,
    config: Config,
    *,
    resolver: Optional[Resolver] = None,
    title_fetcher: Optional[Callable[[str], str]] = None,
) -> Optional[Offer]:
    """Try to turn one URL into a qualifying Amazon Offer (discount + image)."""
    partner_tag = (
        config.amazon_associate_tag if config.amazon_link_mode == "affiliate" else ""
    )
    rewritten = await asyncio.to_thread(
        affiliate_link,
        url,
        marketplace=config.amazon_marketplace,
        partner_tag=partner_tag or "",
        resolver=resolver,
    )
    candidate: Optional[Offer] = None

    asin = extract_asin(rewritten) if rewritten else None
    if rewritten and asin:
        try:
            candidate = await asyncio.to_thread(
                build_offer, text, [url], source_channel="", source_msg_id=None
            )
        except (BuildFailure, ValueError):
            candidate = None
        if candidate is not None and candidate.discount_pct:
            candidate.link = rewritten
            looked_up = await asyncio.to_thread(lookup_by_asin, asin, config)
            if looked_up is not None:
                candidate.title = looked_up.title
                if not candidate.image_url and looked_up.image_url:
                    candidate.image_url = looked_up.image_url
            elif not candidate.image_url:
                fallback = await asyncio.to_thread(fallback_by_title, text, config)
                if (
                    fallback is not None
                    and extract_asin(fallback.link) == asin
                    and fallback.image_url
                ):
                    candidate.title = fallback.title
                    candidate.image_url = fallback.image_url
            return candidate
        # No discount parsed from source text: look up by ASIN first, then search fallback.
        if rewritten and is_amazon_link(url):
            looked_up = await asyncio.to_thread(lookup_by_asin, asin, config)
            if (
                looked_up is not None
                and looked_up.discount_pct
                and looked_up.image_url
            ):
                return looked_up
            fallback = await asyncio.to_thread(fallback_by_title, text, config)
            if (
                fallback is not None
                and extract_asin(fallback.link) == asin
                and fallback.discount_pct
                and fallback.image_url
            ):
                return fallback
        return None
    if not is_amazon_link(url):
        candidate = await asyncio.to_thread(fallback_by_title, text, config)
        if candidate is not None and candidate.discount_pct and candidate.image_url:
            return candidate
    return None


async def select_offer_for_post(
    text: str,
    urls: Iterable[str],
    config: Config,
    *,
    resolver: Optional[Resolver] = None,
    title_fetcher: Optional[Callable[[str], str]] = None,
) -> Optional[Offer]:
    """Return the first URL that yields a qualifying Amazon offer.

    Qualifying means positive discount and non-empty image URL. Later URLs are
    skipped when an earlier one qualifies.
    """
    for url in urls:
        candidate = await _candidate_for_url(
            url,
            text,
            config,
            resolver=resolver,
            title_fetcher=title_fetcher,
        )
        if candidate is not None:
            return candidate
    return None


def _extract_title_for_url(
    text: str, raw_url: str, all_urls: Iterable[str]
) -> Optional[str]:
    """Find the source description line immediately preceding ``raw_url``."""
    lines = (text or "").splitlines()
    if not lines:
        return None
    needles = [needle for needle in (raw_url, clean_url(raw_url)) if needle]
    other_urls = [
        u for u in all_urls if u and u not in needles
    ]
    match_idx: Optional[int] = None
    for idx, line in enumerate(lines):
        if any(needle in line for needle in needles):
            match_idx = idx
            break
    if match_idx is None:
        return None

    def _strip_label_line(value: str) -> str:
        cleaned = value.strip()
        for url in needles:
            cleaned = cleaned.replace(url, " ")
        cleaned = _clean_title_line(cleaned)
        lowered = cleaned.strip().rstrip(":：").strip().lower()
        if lowered in {
            "لينك الشراء", "رابط الشراء", "للشراء", "الشراء", "الرابط",
            "buy", "buy link", "link", "url",
        }:
            return ""
        return cleaned

    same_line = _strip_label_line(lines[match_idx])
    if len(same_line) >= 5 and not any(other in lines[match_idx] for other in other_urls):
        return _truncate(same_line, 180)

    checked = 0
    for idx in range(match_idx - 1, -1, -1):
        raw_line = lines[idx].strip()
        if not raw_line:
            continue
        if any(other in raw_line for other in other_urls):
            break
        cleaned = _strip_label_line(raw_line)
        checked += 1
        if len(cleaned) >= 5:
            return _truncate(cleaned, 180)
        if checked >= 3:
            break
    return None


async def _process_message(
    client: TelegramClient,
    message,
    channel_label: str,
    *,
    conn,
    config: Config,
    source_names: Iterable[str],
    source_usernames: Iterable[str],
    resolver: Optional[Resolver],
    title_fetcher: Optional[Callable[[str], str]],
) -> Optional[int]:
    """Normalize one post and persist it. Returns the offer id if new.

    With ``REQUIRE_AMAZON_LINK=1`` (the default) posts without an Amazon link
    are ignored. Every Amazon link in a copied post is replaced with our
    affiliate link, and source channel names/usernames are rebranded.
    """
    msg_id = getattr(message, "id", None)
    if msg_id is not None and db.offer_exists_by_source(conn, channel_label, int(msg_id)):
        log.debug("already seen %s/%s", channel_label, msg_id)
        return None

    text = getattr(message, "message", None) or getattr(message, "text", None) or ""
    urls = collect_urls(message)
    amazon_urls = [url for url in urls if is_amazon_link(url)]

    # A source may post a third-party redirect (for example 3rrood.com) that
    # lands on Amazon with the source's affiliate tag. Follow those links
    # before deciding the post has no Amazon link. Skip domains that have
    # recently failed, so one dead shortener does not block catch-up.
    foreign_links: dict[str, str] = {}
    if config.require_amazon_link and urls:
        now = time.monotonic()
        eligible_urls = [u for u in urls if not _foreign_domain_cooled(u, now)]
        if eligible_urls:
            foreign_links = await asyncio.to_thread(
                resolve_foreign_amazon_links,
                eligible_urls,
                resolver=resolver,
            )
            resolved_originals = {
                clean_url(key) for key in foreign_links.keys() if clean_url(key)
            }
            succeeded_hosts = {
                _foreign_domain_host(key) for key in resolved_originals if key
            }
            for url in eligible_urls:
                if is_amazon_link(url) or clean_url(url) in resolved_originals:
                    continue
                host = _foreign_domain_host(url)
                if host and host not in succeeded_hosts:
                    _foreign_domain_failures[host] = (
                        time.monotonic() + FOREIGN_DOMAIN_COOLDOWN_SECONDS
                    )
        if not amazon_urls:
            amazon_urls = list(foreign_links.values())

    if config.require_amazon_link:
        partner_tag = (
            config.amazon_associate_tag if config.amazon_link_mode == "affiliate" else ""
        )
        resolved_items: list[tuple[str, str, str]] = []
        seen_asins_in_post: set[str] = set()
        for url in urls:
            if is_amazon_link(url):
                target = url
            else:
                target = (
                    foreign_links.get(url)
                    or foreign_links.get(clean_url(url) or "")
                )
            if not target:
                continue
            rewritten = await asyncio.to_thread(
                affiliate_link,
                target,
                marketplace=config.amazon_marketplace,
                partner_tag=partner_tag or "",
                resolver=resolver,
            )
            asin = extract_asin(rewritten) if rewritten else None
            if not asin:
                continue
            asin = asin.upper()
            if asin in seen_asins_in_post:
                continue
            seen_asins_in_post.add(asin)
            resolved_items.append((asin, rewritten, url))

        if not resolved_items:
            log.info("skip %s/%s: no Amazon product links", channel_label, msg_id)
            return None

        seen_recently = filters.recent_asins(
            conn, hours=config.duplicate_cooldown_hours
        )
        fresh_items = [
            (asin, link, raw_url)
            for asin, link, raw_url in resolved_items
            if asin not in seen_recently
        ]
        if not fresh_items:
            log.info(
                "skip %s/%s: all Amazon product links already posted within %.0fh",
                channel_label,
                msg_id,
                config.duplicate_cooldown_hours,
            )
            return None

        if len(fresh_items) == 1:
            single_api = await asyncio.to_thread(
                lookup_by_asin, fresh_items[0][0], config
            )
            api_offers = {fresh_items[0][0]: single_api} if single_api is not None else {}
        else:
            api_offers = await asyncio.to_thread(
                lookup_by_asins, [asin for asin, _, _ in fresh_items], config
            )

        entries: list[tuple[str, str, Optional[Offer]]] = []
        for asin, rewritten, raw_url in fresh_items:
            api_offer = api_offers.get(asin)
            item_title: Optional[str] = (
                api_offer.title if api_offer is not None else None
            )
            if not item_title:
                product_url = f"https://{config.amazon_marketplace}/dp/{asin}"
                try:
                    if title_fetcher is not None:
                        raw_title = await asyncio.to_thread(title_fetcher, product_url)
                    elif config.amazon_language:
                        raw_title = await asyncio.to_thread(
                            fetch_product_title,
                            product_url,
                            language=config.amazon_language,
                        )
                    else:
                        raw_title = await asyncio.to_thread(
                            fetch_product_title, product_url
                        )
                    if isinstance(raw_title, str) and raw_title.strip():
                        item_title = " ".join(raw_title.split())
                except ProductLookupError as exc:
                    log.warning(
                        "skip html title lookup %s/%s (%s): %s",
                        channel_label, msg_id, asin, exc,
                    )
            if not item_title:
                item_title = _extract_title_for_url(text, raw_url, urls)
            if not item_title and len(fresh_items) == 1:
                try:
                    item_title = extract_title(text, urls)
                except BuildFailure:
                    item_title = None
            if item_title:
                entries.append((item_title, rewritten, api_offer))

        if not entries:
            log.info(
                "skip %s/%s: could not resolve title for Amazon product links",
                channel_label, msg_id,
            )
            return None

        pricing = parse_pricing(text)
        first_title, first_link, first_api = entries[0]
        api_list = [api for _, _, api in entries if api is not None]
        price = (
            first_api.price
            if (first_api is not None and first_api.price is not None)
            else pricing.price
        )
        old_price = (
            first_api.old_price
            if (first_api is not None and first_api.old_price is not None)
            else pricing.old_price
        )
        currency = (
            first_api.currency
            if (first_api is not None and first_api.price is not None)
            else pricing.currency
        )
        api_discounts = [a.discount_pct for a in api_list if a.discount_pct is not None]
        discount_pct = max(api_discounts) if api_discounts else pricing.discount_pct
        image_url = next((a.image_url for a in api_list if a.image_url), None)

        if len(entries) == 1:
            post_text = None
            hash_link = first_link
        else:
            post_text = "\n\n".join(
                f"{title}\nلينك الشراء: {link}" for title, link, _ in entries
            )
            hash_link = "|".join(extract_asin(link) or link for _, link, _ in entries)

        content_hash = make_content_hash(first_title, hash_link, price)
        prev_created = db.offer_created_at_by_hash(conn, content_hash)
        if prev_created is not None:
            if (
                config.duplicate_cooldown_hours <= 0
                or prev_created < hours_ago_iso(config.duplicate_cooldown_hours)
            ):
                salted = sha256_text(content_hash, now_iso()[:10])
                if db.offer_created_at_by_hash(conn, salted) is not None:
                    salted = sha256_text(content_hash, now_iso())
                content_hash = salted

        offer = Offer(
            title=first_title,
            link=first_link,
            price=price,
            old_price=old_price,
            discount_pct=discount_pct,
            currency=currency,
            image_url=image_url,
            source_type=SOURCE_TELEGRAM,
            source_channel=channel_label,
            source_msg_id=int(msg_id) if msg_id is not None else None,
            post_text=post_text,
            content_hash=content_hash,
        )
    else:
        candidate_urls = amazon_urls if amazon_urls else urls
        product_title = None
        if amazon_urls:
            config.require_amazon_links()
            partner_tag = config.amazon_associate_tag if config.amazon_link_mode == "affiliate" else ""
            rewritten = await asyncio.to_thread(
                affiliate_link, pick_deal_url(amazon_urls) or "",
                marketplace=config.amazon_marketplace, partner_tag=partner_tag or "",
                resolver=resolver,
            )
            if rewritten and extract_asin(rewritten):
                product_url = f"https://{config.amazon_marketplace}/dp/{extract_asin(rewritten)}"
                try:
                    if title_fetcher is not None:
                        product_title = await asyncio.to_thread(title_fetcher, product_url)
                    elif config.amazon_language:
                        product_title = await asyncio.to_thread(
                            fetch_product_title,
                            product_url,
                            language=config.amazon_language,
                        )
                    else:
                        product_title = await asyncio.to_thread(fetch_product_title, product_url)
                    if not isinstance(product_title, str) or not product_title.strip():
                        raise ProductLookupError("Amazon returned an empty product title")
                    product_title = " ".join(product_title.split())
                except ProductLookupError as exc:
                    log.warning("skip %s/%s: Amazon title lookup unavailable: %s", channel_label, msg_id, exc)
                    return None
            else:
                log.warning("skip %s/%s: Amazon link could not be resolved/rebuilt", channel_label, msg_id)
                return None
        try:
            offer = build_offer(
                text, candidate_urls, source_channel=channel_label,
                source_msg_id=int(msg_id) if msg_id is not None else None,
                title=product_title,
            )
        except BuildFailure as exc:
            log.info("skip %s/%s: %s", channel_label, msg_id, exc)
            return None
        except ValueError as exc:
            log.warning("invalid offer %s/%s: %s", channel_label, msg_id, exc)
            return None
        offer.post_text = None

    decision = filters.evaluate_offer(conn, offer, config)

    # Only accepted offers need media; rejected rows are stored text-only.
    if decision.accepted and has_image_media(message):
        crop = CropSpec.from_tuple(config.crop_for_source(channel_label))
        image_path = await download_photo(
            client,
            message,
            config.media_dir,
            config.max_image_bytes,
            offer.content_hash,
            crop=crop,
        )
        if image_path:
            offer.image_path = image_path

    offer_id = filters.save_offer(conn, offer, decision)
    if offer_id is None:
        log.info("duplicate skipped: %s", offer.title)
        return None

    if not decision.accepted:
        log.info(
            "rejected #%d [%s] %s: %s",
            offer_id,
            channel_label,
            offer.title,
            decision.detail,
        )
        return None

    log.info(
        "stored #%d [%s] %s | %s %s | -%s%%",
        offer_id,
        channel_label,
        offer.title,
        offer.price if offer.price is not None else "?",
        offer.currency,
        offer.discount_pct if offer.discount_pct is not None else "?",
    )
    return offer_id


async def resolve_sources(
    client: TelegramClient, usernames: Iterable[str]
) -> list[Source]:
    resolved: list[Source] = []
    for name in usernames:
        try:
            entity = await client.get_entity(name)
        except Exception as exc:  # noqa: BLE001 - report and continue
            log.error(
                "source %s unresolved (%s) — join it with the listener account", name, exc
            )
            continue
        label = name if name.startswith("@") else f"@{name}"
        title = getattr(entity, "title", None) or getattr(entity, "first_name", None)
        username = (getattr(entity, "username", None) or "").lstrip("@")
        configured = label.lstrip("@")
        names = tuple(dict.fromkeys(item.strip() for item in (title,) if item and item.strip()))
        usernames_seen = tuple(
            dict.fromkeys(
                item
                for item in (username, configured)
                if item
            )
        )
        resolved.append(
            Source(
                label=label,
                entity=entity,
                names=names,
                usernames=usernames_seen,
            )
        )
    return resolved


async def catch_up(
    client: TelegramClient,
    conn,
    config: Config,
    sources: list[Source],
    *,
    limit: Optional[int] = None,
    lock: Optional[asyncio.Lock] = None,
) -> int:
    """Check each source's newest message; backfill is explicitly opt-in."""
    cap = config.catchup_limit if limit is None else limit
    if cap <= 0:
        return 0
    if config.listener_latest_only:
        cap = 1

    total = 0
    for source in sources:
        try:
            messages = await client.get_messages(source.entity, limit=cap)
        except Exception as exc:  # noqa: BLE001 - one source must not stop others
            log.error("catch-up failed for %s: %s", source.label, exc)
            continue

        stored = 0
        for message in reversed(messages):
            try:
                if await process_message(
                    client,
                    message,
                    source.label,
                    conn=conn,
                    config=config,
                    source_names=source.names,
                    source_usernames=source.usernames,
                    lock=lock,
                ):
                    stored += 1
            except Exception as exc:  # noqa: BLE001 - bad post cannot kill catch-up
                log.exception(
                    "failed to process %s/%s: %s",
                    source.label,
                    getattr(message, "id", "?"),
                    exc,
                )
                await notify_error(config, "listener", exc)
        total += stored
        log.info(
            "catch-up %s: %d message(s), %d new offer(s)",
            source.label,
            len(messages),
            stored,
        )
        if config.catchup_delay_seconds:
            await asyncio.sleep(config.catchup_delay_seconds)
    return total


def _sources_by_chat(sources: list[Source]) -> dict[int, Source]:
    by_chat: dict[int, Source] = {}
    for source in sources:
        try:
            by_chat[get_peer_id(source.entity)] = source
        except Exception:  # noqa: BLE001 - fallback handles this
            continue
    return by_chat


async def on_new_message(
    event,
    *,
    conn,
    config: Config,
    sources: dict[int, Source],
    lock: Optional[asyncio.Lock] = None,
) -> None:
    chat_id = getattr(event, "chat_id", None)
    source = sources.get(chat_id)
    if source is None:
        chat = getattr(event, "chat", None)
        username = (getattr(chat, "username", None) or "").lstrip("@")
        label = f"@{username}" if username else str(chat_id)
        title = getattr(chat, "title", None)
        source = Source(
            label=label,
            entity=chat,
            names=(title,) if title else (),
            usernames=(username,) if username else (),
        )
    try:
        await process_message(
            event.client,
            event.message,
            source.label,
            conn=conn,
            config=config,
            source_names=source.names,
            source_usernames=source.usernames,
            lock=lock,
        )
    except Exception as exc:  # noqa: BLE001 - keep listening after any bad post
        log.exception(
            "live message %s/%s failed: %s",
            source.label,
            getattr(event.message, "id", "?"),
            exc,
        )
        await notify_error(config, "listener", exc)


async def poll_latest(client, conn, config: Config, sources: list[Source], *, lock) -> None:
    """Recover missed updates and retry unavailable titles without scanning history."""
    while True:
        await asyncio.sleep(config.source_poll_interval_seconds)
        await catch_up(client, conn, config, sources, limit=1, lock=lock)


async def run(
    config: Config,
    *,
    catchup: bool = True,
    once: bool = False,
    limit: Optional[int] = None,
    non_interactive: bool = False,
) -> None:
    config.require_listener()
    session_path = Path(config.tg_session_path)
    session_path.parent.mkdir(parents=True, exist_ok=True)

    assert config.tg_api_id is not None and config.tg_api_hash is not None
    conn = db.init_db(config.db_path)
    client = None
    poller = None
    try:
        client = TelegramClient(
            str(session_path),
            config.tg_api_id,
            config.tg_api_hash,
            connection_retries=None,
            retry_delay=5,
            auto_reconnect=True,
            request_retries=5,
        )
        if non_interactive:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError(
                    "listener session is not authorized; run listener.py --once "
                    "interactively on your trusted machine first"
                )
        else:
            await client.start()
        me = await client.get_me()
        log.info(
            "listener account: @%s (id=%s)",
            getattr(me, "username", None) or "unknown",
            getattr(me, "id", "?"),
        )

        sources = await resolve_sources(client, config.source_channels)
        if not sources:
            raise RuntimeError(
                "no source channels could be resolved — join them with the listener account"
            )
        log.info("resolved %d/%d source channels", len(sources), len(config.source_channels))

        lock = asyncio.Lock()
        if not once:
            by_chat = _sources_by_chat(sources)
            handler = functools.partial(
                on_new_message, conn=conn, config=config, sources=by_chat, lock=lock,
            )
            # Register before startup reads so posts arriving during lookup aren't lost.
            client.add_event_handler(
                handler, events.NewMessage(chats=[source.entity for source in sources])
            )
        if catchup:
            stored = await catch_up(client, conn, config, sources, limit=limit, lock=lock)
            log.info("catch-up finished: %d new offer(s)", stored)
        if once:
            log.info("--once requested; exiting after catch-up")
            return

        poller = asyncio.create_task(poll_latest(client, conn, config, sources, lock=lock))
        log.info("listening on %d channel(s), checking newest posts every %ss",
                 len(sources), config.source_poll_interval_seconds)
        await client.run_until_disconnected()
    finally:
        if poller is not None:
            poller.cancel()
            await asyncio.gather(poller, return_exceptions=True)
        try:
            if client is not None:
                await client.disconnect()
        finally:
            conn.close()
            log.info("listener stopped")
