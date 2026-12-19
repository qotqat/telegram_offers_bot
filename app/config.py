"""Environment-driven configuration loaded from `.env` (no settings UI in v1)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping, Optional

from dotenv import load_dotenv

CHANNEL_MODE_ALL = "all"
CHANNEL_MODE_ROUTE = "route"

VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
_LANGUAGE_RE = re.compile(r"^[a-z]{2}(?:_[A-Z]{2})?$")
_CROP_SIDES = ("top", "bottom", "left", "right")

# Creators API OAuth hosts. The credential version is printed on the
# credential CSV downloaded from Associates Central.
AMAZON_CREDENTIAL_VERSIONS = {
    "3.1": "https://api.amazon.com/auth/o2/token",  # North America
    "3.2": "https://api.amazon.co.uk/auth/o2/token",  # Europe
    "3.3": "https://api.amazon.co.jp/auth/o2/token",  # Far East
}


class ConfigError(Exception):
    """Raised when `.env` is missing required or valid values."""


def _split_csv(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_bool(
    raw: Optional[str],
    *,
    name: str,
    errors: list[str],
    default: bool = False,
) -> bool:
    if raw is None or raw.strip() == "":
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    errors.append(f"{name} must be a boolean (0/1/true/false), got {raw!r}")
    return default


def _parse_int(
    raw: Optional[str],
    *,
    name: str,
    default: Optional[int],
    errors: list[str],
    minimum: Optional[int] = None,
    maximum: Optional[int] = None,
) -> Optional[int]:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        errors.append(f"{name} must be an integer, got {raw!r}")
        return default
    if minimum is not None and value < minimum:
        errors.append(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        errors.append(f"{name} must be <= {maximum}, got {value}")
    return value


def _parse_float(
    raw: Optional[str],
    *,
    name: str,
    default: float,
    errors: list[str],
    minimum: Optional[float] = None,
    maximum: Optional[float] = None,
) -> float:
    if raw is None or raw.strip() == "":
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        errors.append(f"{name} must be a number, got {raw!r}")
        return default
    if minimum is not None and value < minimum:
        errors.append(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        errors.append(f"{name} must be <= {maximum}, got {value}")
    return value


def _normalize_crop_channel(raw: str) -> str:
    cleaned = raw.strip().lstrip("@").lower()
    return f"@{cleaned}" if cleaned else ""


def _parse_crop_rules(
    raw: Optional[str], *, errors: list[str]
) -> dict[str, tuple[float, float, float, float]]:
    rules: dict[str, tuple[float, float, float, float]] = {}
    for entry in _split_csv(raw):
        channel_raw, sep, spec = entry.partition(":")
        channel = _normalize_crop_channel(channel_raw)
        if not sep or not channel or not spec.strip():
            errors.append(
                f"IMAGE_CROP_RULES entry {entry!r} must look like '@channel:bottom=10'"
            )
            continue
        sides: dict[str, float] = {side: 0.0 for side in _CROP_SIDES}
        valid_entry = True
        for part in spec.split("+"):
            side_raw, eq, pct_raw = part.partition("=")
            side = side_raw.strip().lower()
            if not eq or side not in _CROP_SIDES:
                errors.append(
                    f"IMAGE_CROP_RULES entry {entry!r} has invalid side {side_raw!r} "
                    f"(expected top, bottom, left, or right)"
                )
                valid_entry = False
                break
            try:
                pct = float(pct_raw.strip())
            except ValueError:
                errors.append(
                    f"IMAGE_CROP_RULES entry {entry!r} has invalid percentage {pct_raw!r}"
                )
                valid_entry = False
                break
            if pct < 0.0 or pct > 40.0:
                errors.append(
                    f"IMAGE_CROP_RULES entry {entry!r} percentage for {side} must be between 0 and 40"
                )
                valid_entry = False
                break
            sides[side] = pct
        if not valid_entry:
            continue
        if sides["top"] + sides["bottom"] >= 80.0 or sides["left"] + sides["right"] >= 80.0:
            errors.append(
                f"IMAGE_CROP_RULES entry {entry!r} crops too much of the image (opposite sides must sum to < 80%)"
            )
            continue
        rules[channel] = (sides["top"], sides["bottom"], sides["left"], sides["right"])
    return rules


@dataclass(slots=True)
class Config:
    # Telegram user account (Telethon listener)
    tg_api_id: Optional[int] = None
    tg_api_hash: Optional[str] = None
    tg_session_path: Path = Path("data/listener_session")

    # Broadcast bot
    bot_token: Optional[str] = None
    owner_id: Optional[int] = None

    # Output channels
    target_channels: list[str] = field(default_factory=list)
    channel_mode: str = CHANNEL_MODE_ALL
    route_rules: list[tuple[str, str]] = field(default_factory=list)

    # Source channels
    source_channels: list[str] = field(default_factory=list)

    # Listener behavior
    catchup_limit: int = 50
    listener_latest_only: bool = True
    source_poll_interval_seconds: int = 30
    catchup_delay_seconds: float = 1.0
    media_dir: Path = Path("data/media")
    max_image_bytes: int = 1024 * 1024
    image_crop_top_pct: float = 0.0
    image_crop_bottom_pct: float = 0.0
    image_crop_left_pct: float = 0.0
    image_crop_right_pct: float = 0.0
    image_crop_rules: dict[str, tuple[float, float, float, float]] = field(
        default_factory=dict
    )

    # Filters / queue
    min_discount_pct: float = 20.0
    exclude_keywords: list[str] = field(default_factory=list)
    post_interval_seconds: int = 360
    max_posts_per_hour: int = 10
    max_per_source_per_hour: int = 3
    fuzzy_threshold: float = 88.0
    duplicate_cooldown_hours: float = 24.0

    # Copied-post behavior (Amazon-only, link/tag/brand rewriting)
    require_amazon_link: bool = True
    amazon_link_mode: str = "plain"
    brand_name: str = "Bosla Deals"
    brand_username: str = "@BoslaDeals"
    brand_url: str = "https://t.me/deals_test"

    # Amazon Creators API (optional at launch)
    amazon_enabled: bool = False
    amazon_credential_id: Optional[str] = None
    amazon_credential_secret: Optional[str] = None
    amazon_credential_version: str = "3.1"
    amazon_associate_tag: Optional[str] = None
    amazon_tag_confirmed: bool = False
    amazon_marketplace: str = "www.amazon.com"
    amazon_language: Optional[str] = None
    amazon_keywords: list[str] = field(default_factory=list)
    amazon_item_count: int = 10
    amazon_min_discount_pct: float = 20.0
    amazon_request_delay_seconds: float = 1.0
    amazon_poll_interval_minutes: int = 30

    # Storage / logging
    db_path: Path = Path("data/offers.db")
    log_path: Path = Path("data/bot.log")
    log_level: str = "INFO"

    # Non-fatal issues found while parsing (shown by the setup check).
    warnings: list[str] = field(default_factory=list)

    # ------------------------------------------------------------------ load
    @classmethod
    def load(
        cls,
        env_file: Optional[str | Path] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> "Config":
        """Load config from `.env` plus process env.

        Real environment variables win over `.env` values, which keeps Docker
        overrides and one-off test runs working without editing files.
        """
        if env is None and env_file is not None:
            path = Path(env_file)
            if path.is_file():
                load_dotenv(path, override=False)
        source = os.environ if env is None else env

        errors: list[str] = []
        warnings: list[str] = []

        def get(name: str) -> Optional[str]:
            value = source.get(name)
            if value is None:
                return None
            value = str(value).strip()
            return value or None

        target_channels = _split_csv(get("TARGET_CHANNELS"))
        source_channels = _split_csv(get("SOURCE_CHANNELS"))
        exclude_keywords = [kw.lower() for kw in _split_csv(get("EXCLUDE_KEYWORDS"))]

        channel_mode = (get("CHANNEL_MODE") or CHANNEL_MODE_ALL).lower()
        if channel_mode not in (CHANNEL_MODE_ALL, CHANNEL_MODE_ROUTE):
            errors.append(
                f"CHANNEL_MODE must be '{CHANNEL_MODE_ALL}' or '{CHANNEL_MODE_ROUTE}', "
                f"got {channel_mode!r}"
            )

        route_rules: list[tuple[str, str]] = []
        for rule in _split_csv(get("ROUTE_RULES")):
            channel, sep, match = rule.partition(":")
            if not sep or not channel.strip() or not match.strip():
                errors.append(
                    f"ROUTE_RULES entry {rule!r} must look like 'channel:match'"
                )
                continue
            route_rules.append((channel.strip(), match.strip().lower()))

        if not target_channels:
            errors.append("TARGET_CHANNELS is required (at least one output channel)")
        else:
            dupes = {c for c in target_channels if target_channels.count(c) > 1}
            if dupes:
                errors.append(f"TARGET_CHANNELS has duplicates: {', '.join(sorted(dupes))}")

        if not source_channels:
            warnings.append(
                "SOURCE_CHANNELS is empty; the listener has nothing to watch"
            )

        catchup_limit = _parse_int(
            get("CATCHUP_LIMIT"),
            name="CATCHUP_LIMIT",
            default=50,
            errors=errors,
            minimum=0,
        )
        catchup_delay = _parse_float(
            get("CATCHUP_DELAY_SECONDS"),
            name="CATCHUP_DELAY_SECONDS",
            default=1.0,
            errors=errors,
            minimum=0,
        )
        max_image_bytes = _parse_int(
            get("MAX_IMAGE_BYTES"),
            name="MAX_IMAGE_BYTES",
            default=1024 * 1024,
            errors=errors,
            minimum=10 * 1024,
        )
        crop_top = _parse_float(
            get("IMAGE_CROP_TOP_PCT"),
            name="IMAGE_CROP_TOP_PCT",
            default=0.0,
            errors=errors,
            minimum=0.0,
            maximum=40.0,
        )
        crop_bottom = _parse_float(
            get("IMAGE_CROP_BOTTOM_PCT"),
            name="IMAGE_CROP_BOTTOM_PCT",
            default=0.0,
            errors=errors,
            minimum=0.0,
            maximum=40.0,
        )
        crop_left = _parse_float(
            get("IMAGE_CROP_LEFT_PCT"),
            name="IMAGE_CROP_LEFT_PCT",
            default=0.0,
            errors=errors,
            minimum=0.0,
            maximum=40.0,
        )
        crop_right = _parse_float(
            get("IMAGE_CROP_RIGHT_PCT"),
            name="IMAGE_CROP_RIGHT_PCT",
            default=0.0,
            errors=errors,
            minimum=0.0,
            maximum=40.0,
        )
        if crop_top + crop_bottom >= 80.0:
            errors.append("IMAGE_CROP_TOP_PCT + IMAGE_CROP_BOTTOM_PCT must be < 80")
        if crop_left + crop_right >= 80.0:
            errors.append("IMAGE_CROP_LEFT_PCT + IMAGE_CROP_RIGHT_PCT must be < 80")
        crop_rules = _parse_crop_rules(get("IMAGE_CROP_RULES"), errors=errors)

        if channel_mode == CHANNEL_MODE_ROUTE:
            if not route_rules:
                warnings.append(
                    "CHANNEL_MODE=route but ROUTE_RULES is empty; every offer will "
                    "fall back to the first target channel"
                )
            for channel, _match in route_rules:
                if channel not in target_channels:
                    warnings.append(
                        f"ROUTE_RULES targets {channel} which is not in TARGET_CHANNELS"
                    )

        min_discount = _parse_float(
            get("MIN_DISCOUNT_PCT"),
            name="MIN_DISCOUNT_PCT",
            default=20.0,
            errors=errors,
            minimum=0,
            maximum=100,
        )
        post_interval = _parse_int(
            get("POST_INTERVAL_SECONDS"),
            name="POST_INTERVAL_SECONDS",
            default=360,
            errors=errors,
            minimum=0,
        )
        max_per_hour = _parse_int(
            get("MAX_POSTS_PER_HOUR"),
            name="MAX_POSTS_PER_HOUR",
            default=10,
            errors=errors,
            minimum=1,
        )
        max_per_source = _parse_int(
            get("MAX_PER_SOURCE_PER_HOUR"),
            name="MAX_PER_SOURCE_PER_HOUR",
            default=3,
            errors=errors,
            minimum=1,
        )
        fuzzy_threshold = _parse_float(
            get("FUZZY_THRESHOLD"),
            name="FUZZY_THRESHOLD",
            default=88.0,
            errors=errors,
            minimum=0,
            maximum=100,
        )
        duplicate_cooldown_hours = _parse_float(
            get("DUPLICATE_COOLDOWN_HOURS"),
            name="DUPLICATE_COOLDOWN_HOURS",
            default=24.0,
            errors=errors,
            minimum=0.0,
        )

        require_amazon_link = _parse_bool(
            get("REQUIRE_AMAZON_LINK"),
            name="REQUIRE_AMAZON_LINK",
            errors=errors,
            default=True,
        )
        amazon_link_mode = (get("AMAZON_LINK_MODE") or "plain").lower()
        if amazon_link_mode not in {"plain", "affiliate"}:
            errors.append("AMAZON_LINK_MODE must be 'plain' or 'affiliate'")
        brand_name = get("BRAND_NAME") or "Bosla Deals"
        brand_username = get("BRAND_USERNAME") or "@BoslaDeals"
        if not brand_username.startswith("@"):
            brand_username = "@" + brand_username
        brand_url = get("BRAND_URL") or (
            "https://t.me/" + brand_username.lstrip("@")
        )

        owner_raw = get("OWNER_ID")
        if owner_raw and owner_raw.startswith("@"):
            errors.append(
                "OWNER_ID must be your positive numeric Telegram user ID, not a "
                "username; get the Id value from @userinfobot"
            )
            owner_id = None
        else:
            owner_id = _parse_int(
                owner_raw, name="OWNER_ID", default=None, errors=errors, minimum=1
            )

        log_level = (get("LOG_LEVEL") or "INFO").upper()
        if log_level not in VALID_LOG_LEVELS:
            errors.append(
                f"LOG_LEVEL must be one of {', '.join(sorted(VALID_LOG_LEVELS))}, "
                f"got {log_level!r}"
            )

        amazon_enabled = _parse_bool(get("AMAZON_ENABLED"), name="AMAZON_ENABLED", errors=errors)
        amazon_id = get("AMAZON_CREDENTIAL_ID")
        amazon_secret = get("AMAZON_CREDENTIAL_SECRET")
        amazon_tag = get("AMAZON_ASSOCIATE_TAG")
        amazon_version = get("AMAZON_CREDENTIAL_VERSION") or "3.1"
        amazon_marketplace = (
            (get("AMAZON_MARKETPLACE") or "www.amazon.com")
            .lower()
            .removeprefix("https://")
            .removeprefix("http://")
            .rstrip("/")
        )
        amazon_language = get("AMAZON_LANGUAGE")
        if amazon_language is not None and not _LANGUAGE_RE.fullmatch(amazon_language):
            errors.append(
                "AMAZON_LANGUAGE must be a locale code like 'ar_AE' or 'en_AE', "
                f"got {amazon_language!r}"
            )
        amazon_keywords: list[str] = []
        for keyword in _split_csv(get("AMAZON_KEYWORDS")):
            if keyword.lower() not in {item.lower() for item in amazon_keywords}:
                amazon_keywords.append(keyword)
        amazon_item_count = _parse_int(
            get("AMAZON_ITEM_COUNT"),
            name="AMAZON_ITEM_COUNT",
            default=10,
            errors=errors,
            minimum=1,
            maximum=10,
        )
        amazon_min_discount = _parse_float(
            get("AMAZON_MIN_DISCOUNT_PCT"),
            name="AMAZON_MIN_DISCOUNT_PCT",
            default=20.0,
            errors=errors,
            minimum=0,
            maximum=100,
        )
        amazon_request_delay = _parse_float(
            get("AMAZON_REQUEST_DELAY_SECONDS"),
            name="AMAZON_REQUEST_DELAY_SECONDS",
            default=1.0,
            errors=errors,
            minimum=0,
        )
        if amazon_enabled:
            missing = [
                name
                for name, value in (
                    ("AMAZON_CREDENTIAL_ID", amazon_id),
                    ("AMAZON_CREDENTIAL_SECRET", amazon_secret),
                    ("AMAZON_ASSOCIATE_TAG", amazon_tag),
                )
                if not value
            ]
            if missing:
                errors.append(
                    "AMAZON_ENABLED=1 but missing: " + ", ".join(missing)
                )
            if not amazon_keywords:
                errors.append("AMAZON_ENABLED=1 but AMAZON_KEYWORDS is empty")
            if amazon_version not in AMAZON_CREDENTIAL_VERSIONS:
                errors.append(
                    "AMAZON_CREDENTIAL_VERSION must be one of "
                    f"{', '.join(sorted(AMAZON_CREDENTIAL_VERSIONS))}, got "
                    f"{amazon_version!r} (regenerate credentials if you only have 2.x)"
                )
            if "/" in amazon_marketplace:
                errors.append(
                    "AMAZON_MARKETPLACE must be a host like www.amazon.com, "
                    f"got {amazon_marketplace!r}"
                )

        cfg = cls(
            tg_api_id=_parse_int(get("TG_API_ID"), name="TG_API_ID", default=None, errors=errors),
            tg_api_hash=get("TG_API_HASH"),
            tg_session_path=Path(get("TG_SESSION_PATH") or "data/listener_session"),
            bot_token=get("BOT_TOKEN"),
            owner_id=owner_id,
            target_channels=target_channels,
            channel_mode=channel_mode,
            route_rules=route_rules,
            source_channels=source_channels,
            catchup_limit=catchup_limit if catchup_limit is not None else 50,
            listener_latest_only=_parse_bool(
                get("LISTENER_LATEST_ONLY"), name="LISTENER_LATEST_ONLY",
                default=True, errors=errors,
            ),
            source_poll_interval_seconds=_parse_int(
                get("SOURCE_POLL_INTERVAL_SECONDS"), name="SOURCE_POLL_INTERVAL_SECONDS",
                default=30, minimum=5, errors=errors,
            ) or 30,
            catchup_delay_seconds=catchup_delay,
            media_dir=Path(get("MEDIA_DIR") or "data/media"),
            max_image_bytes=max_image_bytes or 1024 * 1024,
            image_crop_top_pct=crop_top,
            image_crop_bottom_pct=crop_bottom,
            image_crop_left_pct=crop_left,
            image_crop_right_pct=crop_right,
            image_crop_rules=crop_rules,
            min_discount_pct=min_discount,
            exclude_keywords=exclude_keywords,
            post_interval_seconds=post_interval or 360,
            max_posts_per_hour=max_per_hour or 10,
            max_per_source_per_hour=max_per_source or 3,
            fuzzy_threshold=fuzzy_threshold,
            duplicate_cooldown_hours=duplicate_cooldown_hours,
            require_amazon_link=require_amazon_link,
            amazon_link_mode=amazon_link_mode,
            brand_name=brand_name,
            brand_username=brand_username,
            brand_url=brand_url,
            amazon_enabled=amazon_enabled,
            amazon_credential_id=amazon_id,
            amazon_credential_secret=amazon_secret,
            amazon_credential_version=amazon_version,
            amazon_associate_tag=amazon_tag,
            amazon_tag_confirmed=_parse_bool(
                get("AMAZON_TAG_CONFIRMED"), name="AMAZON_TAG_CONFIRMED", errors=errors,
            ),
            amazon_marketplace=amazon_marketplace,
            amazon_language=amazon_language,
            amazon_keywords=amazon_keywords,
            amazon_item_count=amazon_item_count or 10,
            amazon_min_discount_pct=amazon_min_discount,
            amazon_request_delay_seconds=amazon_request_delay,
            amazon_poll_interval_minutes=_parse_int(
                get("AMAZON_POLL_INTERVAL_MINUTES"),
                name="AMAZON_POLL_INTERVAL_MINUTES",
                default=30,
                errors=errors,
                minimum=5,
            )
            or 30,
            db_path=Path(get("DB_PATH") or "data/offers.db"),
            log_path=Path(get("LOG_PATH") or "data/bot.log"),
            log_level=log_level,
            warnings=warnings,
        )

        if errors:
            raise ConfigError(
                "Invalid configuration:\n  - " + "\n  - ".join(errors)
            )
        return cfg

    # --------------------------------------------------------------- checks
    def _require(self, names: Iterable[tuple[str, object]]) -> None:
        missing = [name for name, value in names if not value]
        if missing:
            raise ConfigError("Missing required configuration: " + ", ".join(missing))

    def require_listener(self) -> None:
        """Everything the Telethon listener process needs."""
        required: list[tuple[str, object]] = [
            ("TG_API_ID", self.tg_api_id),
            ("TG_API_HASH", self.tg_api_hash),
            ("SOURCE_CHANNELS", self.source_channels),
        ]
        self._require(required)
        if self.require_amazon_link:
            self.require_amazon_links()

    def require_bot(self) -> None:
        """Everything the broadcaster needs (owner alerts are optional)."""
        self._require(
            (
                ("BOT_TOKEN", self.bot_token),
                ("TARGET_CHANNELS", self.target_channels),
            )
        )

    def require_amazon_links(self) -> None:
        """Plain copying never trusts or uses a configured affiliate tag."""
        if self.amazon_link_mode not in {"plain", "affiliate"}:
            raise ConfigError("AMAZON_LINK_MODE must be 'plain' or 'affiliate'")
        self.require_marketplace()
        if self.amazon_link_mode == "affiliate":
            self.require_affiliate()

    def require_marketplace(self) -> None:
        from .links import is_amazon_host, is_short_amazon_link

        self._require((("AMAZON_MARKETPLACE", self.amazon_marketplace),))
        host = self.amazon_marketplace
        if (
            any(char in host for char in "/:@?# ")
            or not is_amazon_host(host)
            or is_short_amazon_link("https://" + host)
        ):
            raise ConfigError("AMAZON_MARKETPLACE must be an Amazon storefront host")

    def require_affiliate(self) -> None:
        """Affiliate publishing still requires an explicitly confirmed own tag."""
        self.require_marketplace()
        self._require((("AMAZON_ASSOCIATE_TAG", self.amazon_associate_tag),))
        if not (self.amazon_associate_tag or "").strip():
            raise ConfigError("AMAZON_ASSOCIATE_TAG must be your own confirmed Tracking ID")
        if not self.amazon_tag_confirmed:
            raise ConfigError(
                "Set AMAZON_TAG_CONFIRMED=1 only after verifying your own Amazon "
                "Tracking ID and its marketplace in Associates Central"
            )

    def require_broadcaster(self) -> None:
        """Validate the selected plain/affiliate publishing mode."""
        self.require_bot()
        if self.require_amazon_link:
            self.require_amazon_links()

    def require_owner(self) -> None:
        """The numeric owner id used by admin commands and crash alerts."""
        if type(self.owner_id) is not int or self.owner_id <= 0:
            raise ConfigError(
                "OWNER_ID must be your positive numeric Telegram user ID; "
                "get the Id value from @userinfobot"
            )

    def require_amazon(self) -> None:
        """Everything the Amazon poller needs (only when enabled)."""
        if not self.amazon_enabled:
            return
        self._require(
            (
                ("AMAZON_CREDENTIAL_ID", self.amazon_credential_id),
                ("AMAZON_CREDENTIAL_SECRET", self.amazon_credential_secret),
                ("AMAZON_ASSOCIATE_TAG", self.amazon_associate_tag),
                ("AMAZON_KEYWORDS", self.amazon_keywords),
            )
        )
        self.require_affiliate()

    # ------------------------------------------------------------ helpers
    def crop_for_source(self, channel_label: str) -> tuple[float, float, float, float]:
        """Return (top, bottom, left, right) crop percentages for a source channel."""
        key = _normalize_crop_channel(channel_label)
        if key and key in self.image_crop_rules:
            return self.image_crop_rules[key]
        return (
            self.image_crop_top_pct,
            self.image_crop_bottom_pct,
            self.image_crop_left_pct,
            self.image_crop_right_pct,
        )

    @property
    def amazon_ready(self) -> bool:
        return bool(
            self.amazon_enabled
            and self.amazon_credential_id
            and self.amazon_credential_secret
            and self.amazon_associate_tag
            and self.amazon_tag_confirmed
            and self.amazon_keywords
        )

    def account_checklist(self) -> list[tuple[str, bool, str]]:
        """Human-readable launch checklist derived from config values."""
        return [
            (
                "Telegram api_id/api_hash",
                bool(self.tg_api_id and self.tg_api_hash),
                "my.telegram.org -> API development tools",
            ),
            (
                "Bot token",
                bool(self.bot_token),
                "@BotFather; bot must be channel admin",
            ),
            (
                "Owner user id",
                bool(self.owner_id),
                "get it from @userinfobot",
            ),
            (
                "Target channels",
                bool(self.target_channels),
                "bot admin with post rights in each",
            ),
            (
                "Source channels",
                bool(self.source_channels),
                "comma-separated @usernames the listener account has joined",
            ),
            (
                "Amazon Creators API",
                self.amazon_ready,
                "optional for launch (AMAZON_ENABLED=0 = Telegram-only); "
                "Credential ID + Secret + version 3.x + tag + keywords",
            ),
            (
                "Amazon affiliate tag",
                bool(self.amazon_associate_tag and self.amazon_tag_confirmed),
                "verify your own Tracking ID + marketplace, then AMAZON_TAG_CONFIRMED=1",
            ),
        ]
