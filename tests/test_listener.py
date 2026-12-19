"""Listener helper tests (no network, no real Telegram session)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageEntityTextUrl, MessageEntityUrl

from app import db, listener
from app.config import Config
from app.ingest import pick_deal_url
from app.listener import collect_urls, process_message
from app.models import Offer, SOURCE_AMAZON


def fake_message(
    *,
    msg_id: int = 1,
    text: str = "",
    entities: tuple = (),
    markup=None,
    photo=None,
    document=None,
    file_size=None,
    media=None,
):
    return SimpleNamespace(
        id=msg_id,
        message=text,
        reply_markup=markup,
        photo=photo,
        document=document,
        media=media,
        file=SimpleNamespace(size=file_size) if file_size is not None else None,
        get_entities_text=lambda: list(entities),
    )


class FakeClient:
    def __init__(self, payload: bytes = b"jpeg-bytes") -> None:
        self.payload = payload
        self.downloads = 0

    async def download_media(self, message, file):
        self.downloads += 1
        path = Path(file)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.payload)
        return str(path)


@pytest.fixture()
def config(tmp_path) -> Config:
    return Config(
        media_dir=tmp_path / "media",
        max_image_bytes=1024 * 1024,
        require_amazon_link=False,
    )


@pytest.fixture()
def amazon_config(tmp_path, monkeypatch) -> Config:
    monkeypatch.setattr(listener, "fetch_product_title", lambda url: "Amazon product title")
    return Config(
        media_dir=tmp_path / "media",
        max_image_bytes=1024 * 1024,
        require_amazon_link=True,
        amazon_link_mode="affiliate",
        amazon_associate_tag="ours-21",
        amazon_tag_confirmed=True,
        amazon_marketplace="www.amazon.eg",
        brand_name="Bosla Deals",
        brand_username="@deals_test",
        brand_url="https://t.me/deals_test",
    )


@pytest.fixture()
def conn(tmp_path):
    connection = db.init_db(tmp_path / "offers.db")
    yield connection
    connection.close()


def test_ingests_and_rewrites_bare_amazon_link(conn, amazon_config):
    message = fake_message(text="Sony headphones\nwww.amazon.eg/dp/B0CH8DKDKN?tag=other-21")
    offer_id = asyncio.run(process_message(
        FakeClient(), message, "@deals_me", conn=conn, config=amazon_config,
    ))
    assert offer_id is not None
    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert "tag=ours-21" in stored.post_text
    assert "other-21" not in stored.post_text


def test_collect_urls_from_entities_text_and_buttons() -> None:
    markup = SimpleNamespace(
        rows=[
            SimpleNamespace(
                buttons=[SimpleNamespace(type=SimpleNamespace(url="https://button.example/p/9"))]
            )
        ]
    )
    message = fake_message(
        text="Buy: https://raw.example/x then https://t.me/+invite",
        entities=(
            (MessageEntityUrl(offset=5, length=22), "https://raw.example/x"),
            (MessageEntityTextUrl(offset=0, length=3, url="https://hidden.example/y"), "Buy"),
        ),
        markup=markup,
    )

    urls = collect_urls(message)
    assert "https://raw.example/x" in urls
    assert "https://hidden.example/y" in urls
    assert "https://button.example/p/9" in urls
    assert urls.count("https://raw.example/x") == 1
    assert pick_deal_url(urls) != "https://t.me/+invite"


def test_collect_urls_from_caption_entities() -> None:
    message = fake_message(
        text="Buy now",
        media=SimpleNamespace(
            caption_entities=[
                MessageEntityTextUrl(
                    offset=0, length=3, url="https://www.amazon.eg/dp/B0CH8DKDKN"
                )
            ]
        ),
    )

    assert collect_urls(message) == ["https://www.amazon.eg/dp/B0CH8DKDKN"]


def test_process_message_stores_offer_and_photo(conn, config) -> None:
    message = fake_message(
        msg_id=101,
        text="🔥 Air Fryer 5.8QT\nPrice: $49.99 was $79.99\nhttps://shop.example.com/p/1",
        photo=True,
        file_size=2048,
    )
    client = FakeClient()

    offer_id = asyncio.run(
        process_message(client, message, "@chan", conn=conn, config=config)
    )

    assert offer_id is not None
    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert stored.title == "Air Fryer 5.8QT"
    assert stored.price == 49.99
    assert stored.old_price == 79.99
    assert stored.image_path is not None
    assert Path(stored.image_path).is_file()
    assert client.downloads == 1


def test_process_message_skips_seen_and_duplicate_posts(conn, config) -> None:
    client = FakeClient()
    message = fake_message(
        msg_id=7,
        text="Sony XM5\nPrice: $299 was $399\nhttps://shop.example.com/sony",
    )

    first = asyncio.run(
        process_message(client, message, "@chan", conn=conn, config=config)
    )
    again = asyncio.run(
        process_message(client, message, "@chan", conn=conn, config=config)
    )
    # Same deal re-posted under a new message id: exact hash dedupe applies.
    repost = fake_message(
        msg_id=8,
        text="Sony XM5\nPrice: $299 was $399\nhttps://shop.example.com/sony",
    )
    duplicate = asyncio.run(
        process_message(client, repost, "@chan", conn=conn, config=config)
    )

    assert first is not None
    assert again is None
    assert duplicate is None
    assert conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 1


def test_process_message_skips_oversized_photo(conn, config) -> None:
    message = fake_message(
        msg_id=3,
        text="Deal\nPrice: $10\nhttps://shop.example.com/x",
        photo=True,
        file_size=listener._DEFAULT_MAX_RAW_IMAGE_BYTES + 1,
    )
    client = FakeClient()

    offer_id = asyncio.run(
        process_message(client, message, "@chan", conn=conn, config=config)
    )

    assert offer_id is not None
    assert client.downloads == 0
    assert db.get_offer(conn, offer_id).image_path is None


def test_process_message_without_link_is_skipped(conn, config) -> None:
    message = fake_message(msg_id=4, text="Just a text post with no links")
    assert (
        asyncio.run(
            process_message(FakeClient(), message, "@chan", conn=conn, config=config)
        )
        is None
    )


def test_process_message_rejects_low_discount_without_downloading(
    conn, config
) -> None:
    message = fake_message(
        msg_id=201,
        text=(
            "Weak deal\n"
            "Price: $100 was $105\n"
            "https://shop.example.com/weak"
        ),
        photo=True,
        file_size=1024,
    )
    client = FakeClient()

    offer_id = asyncio.run(
        process_message(client, message, "@chan", conn=conn, config=config)
    )

    assert offer_id is None
    assert client.downloads == 0
    row = conn.execute("SELECT status FROM offers").fetchone()
    assert row["status"] == "rejected"


def test_process_message_rejects_near_duplicate(conn, config) -> None:
    client = FakeClient()
    first = fake_message(
        msg_id=301,
        text=(
            "Sony WH-1000XM5 Headphones\n"
            "Price: $299 was $399\n"
            "https://shop.example.com/a"
        ),
    )
    repost = fake_message(
        msg_id=302,
        text=(
            "Sony WH-1000XM5 Headphones!\n"
            "Price: $305\n"
            "https://other.example.com/b"
        ),
    )

    first_id = asyncio.run(
        process_message(client, first, "@chan", conn=conn, config=config)
    )
    duplicate_id = asyncio.run(
        process_message(client, repost, "@chan", conn=conn, config=config)
    )

    assert first_id is not None
    assert duplicate_id is None
    statuses = [
        row["status"]
        for row in conn.execute("SELECT status FROM offers ORDER BY id")
    ]
    assert statuses == ["pending", "rejected"]


def test_amazon_post_is_copied_with_our_link_and_brand(conn, amazon_config) -> None:
    message = fake_message(
        msg_id=401,
        text=(
            "🔥 Sony WH-1000XM5 Headphones\n"
            "Price: $299 (was $399)\n"
            "https://www.amazon.com/dp/B09XS7JWHH?tag=other-20\n"
            "More deals: https://t.me/deals_me or @deals_me\n"
            "By Deals Me"
        ),
    )

    offer_id = asyncio.run(
        process_message(
            FakeClient(),
            message,
            "@deals_me",
            conn=conn,
            config=amazon_config,
            source_names=("Deals Me",),
            source_usernames=("deals_me",),
        )
    )

    assert offer_id is not None
    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert stored.link == "https://www.amazon.eg/dp/B09XS7JWHH?tag=ours-21"
    assert stored.post_text is not None
    assert "tag=ours-21" in stored.post_text
    assert "other-20" not in stored.post_text
    assert "Bosla Deals" in stored.post_text
    assert "@deals_test" in stored.post_text
    assert "https://t.me/deals_test" in stored.post_text
    assert "@deals_me" not in stored.post_text
    assert "Amazon.com" not in stored.post_text


def test_non_amazon_post_is_ignored_when_amazon_required(
    conn, amazon_config
) -> None:
    message = fake_message(
        msg_id=402,
        text="Air Fryer\nPrice: $49.99\nhttps://shop.example.com/p/1",
    )
    offer_id = asyncio.run(
        process_message(
            FakeClient(),
            message,
            "@chan",
            conn=conn,
            config=amazon_config,
            resolver=lambda url: None,
        )
    )
    assert offer_id is None
    assert conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 0


def test_short_amazon_link_is_resolved_and_rewritten(conn, amazon_config) -> None:
    resolved = []

    def resolver(url: str) -> str:
        resolved.append(url)
        return (
            "https://www.amazon.eg/dp/B0CH8DKDKN?"
            "tag=their-21&linkCode=sl2&ascsubtag=abc"
        )

    message = fake_message(
        msg_id=403,
        text="Wireless Earbuds\nPrice: 999 EGP\nhttps://link.amazon/B0dpfzV4h",
    )

    offer_id = asyncio.run(
        process_message(
            FakeClient(),
            message,
            "@chan",
            conn=conn,
            config=amazon_config,
            resolver=resolver,
        )
    )

    assert resolved
    assert set(resolved) == {"https://link.amazon/B0dpfzV4h"}
    stored = db.get_offer(conn, offer_id)
    assert stored.link == "https://www.amazon.eg/dp/B0CH8DKDKN?tag=ours-21"
    assert "https://link.amazon/B0dpfzV4h" not in stored.post_text
    assert "tag=ours-21" in stored.post_text


def test_amazon_button_link_is_appended_to_copied_text(conn, amazon_config) -> None:
    markup = SimpleNamespace(
        rows=[
            SimpleNamespace(
                buttons=[
                    SimpleNamespace(
                        type=SimpleNamespace(
                            url="https://www.amazon.com/dp/B000000001?tag=their-20"
                        )
                    )
                ]
            )
        ]
    )
    message = fake_message(msg_id=404, text="Air Fryer 5.8QT\n$49.99", markup=markup)

    offer_id = asyncio.run(
        process_message(FakeClient(), message, "@chan", conn=conn, config=amazon_config)
    )

    stored = db.get_offer(conn, offer_id)
    assert stored.post_text is not None
    assert "https://www.amazon.eg/dp/B000000001?tag=ours-21" in stored.post_text
    assert "their-20" not in stored.post_text


def test_unresolvable_short_link_is_skipped(conn, amazon_config) -> None:
    message = fake_message(
        msg_id=405,
        text="Deal\n$10\nhttps://link.amazon/B0dpfzV4h",
    )

    offer_id = asyncio.run(
        process_message(
            FakeClient(),
            message,
            "@chan",
            conn=conn,
            config=amazon_config,
            resolver=lambda url: None,
        )
    )

    assert offer_id is None
    assert conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 0


def test_every_amazon_link_is_rewritten(conn, amazon_config) -> None:
    message = fake_message(
        msg_id=406,
        text=(
            "Two products\n"
            "First: https://www.amazon.com/dp/B000000002?tag=their-20\n"
            "Second: https://www.amazon.com/dp/B000000003?tag=their-21"
        ),
    )

    offer_id = asyncio.run(
        process_message(FakeClient(), message, "@chan", conn=conn, config=amazon_config)
    )

    stored = db.get_offer(conn, offer_id)
    assert "their-20" not in stored.post_text
    assert "their-21" not in stored.post_text
    assert stored.post_text.count("tag=ours-21") == 2

def test_third_party_redirect_link_is_resolved_and_rewritten(
    conn, amazon_config
) -> None:
    resolved: list[str] = []

    def resolver(url: str) -> str:
        resolved.append(url)
        return (
            "https://www.amazon.eg/dp/B0CH8DKDKN?"
            "tag=their-21&linkCode=sl2"
        )

    message = fake_message(
        msg_id=407,
        text=(
            "Wireless Earbuds\n"
            "Price: 999 EGP\n"
            "https://3rrood.com/PHVVsLyN\n"
            "More: https://t.me/deals_me"
        ),
    )

    offer_id = asyncio.run(
        process_message(
            FakeClient(),
            message,
            "@deals_me",
            conn=conn,
            config=amazon_config,
            source_names=("Deals Me",),
            source_usernames=("deals_me",),
            resolver=resolver,
        )
    )

    assert offer_id is not None
    assert set(resolved) == {"https://3rrood.com/PHVVsLyN"}

    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert stored.link == (
        "https://www.amazon.eg/dp/B0CH8DKDKN?tag=ours-21"
    )
    assert "3rrood.com" not in stored.post_text
    assert "their-21" not in stored.post_text
    assert "tag=ours-21" in stored.post_text


def test_process_message_falls_back_to_amazon_api_title_search(
    conn, amazon_config, monkeypatch
) -> None:
    fallback = Offer(
        title="API Title Product",
        link="https://www.amazon.eg/dp/B0CH8DKDKN?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="fallback-hash-1",
        price=25.0,
        currency="EGP",
        image_url="https://img.example/large.jpg",
    )
    monkeypatch.setattr(listener, "affiliate_link", lambda *a, **k: None)
    monkeypatch.setattr(listener, "fallback_by_title", lambda *a, **k: fallback)
    message = fake_message(
        msg_id=408,
        text="Deal\n$10\nhttps://link.amazon/B0dpfzV4h",
    )

    offer_id = asyncio.run(
        process_message(
            FakeClient(), message, "@chan", conn=conn, config=amazon_config
        )
    )

    assert offer_id is not None
    stored = db.get_offer(conn, offer_id)
    assert stored.title == "API Title Product"
    assert stored.link == "https://www.amazon.eg/dp/B0CH8DKDKN?tag=ours-21"
    assert stored.image_url == "https://img.example/large.jpg"
    assert stored.status == "pending"


def test_process_message_skips_when_title_fallback_has_no_discount(
    conn, amazon_config, monkeypatch
) -> None:
    monkeypatch.setattr(listener, "affiliate_link", lambda *a, **k: None)
    monkeypatch.setattr(listener, "fallback_by_title", lambda *a, **k: None)
    message = fake_message(
        msg_id=409,
        text="Deal\n$10\nhttps://link.amazon/B0dpfzV4h",
    )

    offer_id = asyncio.run(
        process_message(
            FakeClient(), message, "@chan", conn=conn, config=amazon_config
        )
    )

    assert offer_id is None
    assert conn.execute("SELECT COUNT(*) FROM offers").fetchone()[0] == 0


def test_process_message_downloads_image_document_crops_watermark_and_compresses(
    conn, tmp_path
) -> None:
    import io
    import os
    from PIL import Image, ImageDraw

    # Build a noisy PNG > max_image_bytes with a red bottom watermark strip.
    width, height = 900, 700
    img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, int(height * 0.9), width, height), fill=(220, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    cfg = Config(
        media_dir=tmp_path / "media",
        max_image_bytes=120_000,
        require_amazon_link=False,
        image_crop_rules={"@deals_me": (0.0, 10.0, 0.0, 0.0)},
    )
    assert len(png_bytes) > cfg.max_image_bytes

    message = fake_message(
        msg_id=410,
        text="🔥 Air Fryer 5.8QT\nPrice: $49.99 was $79.99\nhttps://shop.example.com/p/1",
        photo=None,
        document=SimpleNamespace(mime_type="image/png", size=len(png_bytes)),
    )
    client = FakeClient(payload=png_bytes)

    offer_id = asyncio.run(
        process_message(client, message, "@deals_me", conn=conn, config=cfg)
    )

    assert offer_id is not None
    assert client.downloads == 1
    stored = db.get_offer(conn, offer_id)
    assert stored is not None and stored.image_path is not None
    out_path = Path(stored.image_path)
    assert out_path.is_file()
    assert out_path.stat().st_size <= cfg.max_image_bytes
    with Image.open(out_path) as out:
        assert out.format == "JPEG"
        # Original 900x700 cropped bottom 10% -> 900x630 (10:7 aspect ratio),
        # then downscaled proportionally if needed to fit under max_image_bytes.
        assert out.size[0] <= 900 and out.size[1] <= 630
        assert out.size[0] / out.size[1] == pytest.approx(900 / 630, rel=0.01)


def test_amazon_link_uses_arabic_asin_lookup_title_when_available(
    conn, amazon_config, monkeypatch
) -> None:
    arabic_offer = Offer(
        title="فيليبس افينت جهاز تعقيم بالبخار للميكروويف",
        link="https://www.amazon.eg/dp/B003P9WSVC?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="asin-lookup-hash",
        price=1089.0,
        discount_pct=62.0,
        currency="EGP",
        image_url="https://m.media-amazon.com/images/I/example.jpg",
    )
    monkeypatch.setattr(listener, "lookup_by_asin", lambda *a, **k: arabic_offer)
    message = fake_message(
        msg_id=411,
        text=(
            "عرض على Philips Avent جهاز تعقيم الببرونات بـ 1089 جنيه\n"
            "62% off\n"
            "https://www.amazon.eg/dp/B003P9WSVC?tag=their-21"
        ),
    )

    offer_id = asyncio.run(
        process_message(FakeClient(), message, "@deals_me", conn=conn, config=amazon_config)
    )

    assert offer_id is not None
    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert stored.title == "فيليبس افينت جهاز تعقيم بالبخار للميكروويف"
    assert stored.image_url == "https://m.media-amazon.com/images/I/example.jpg"
    assert stored.link == "https://www.amazon.eg/dp/B003P9WSVC?tag=ours-21"


def test_multi_product_post_ignores_non_amazon_and_keeps_one_image(
    conn, amazon_config, monkeypatch
) -> None:
    offer1 = Offer(
        title="المنتج الأول",
        link="https://www.amazon.eg/dp/B000000001?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-1",
        price=100.0,
        discount_pct=30.0,
        currency="EGP",
    )
    offer2 = Offer(
        title="المنتج الثاني",
        link="https://www.amazon.eg/dp/B000000002?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-2",
        price=200.0,
        discount_pct=25.0,
        currency="EGP",
    )
    monkeypatch.setattr(
        listener,
        "lookup_by_asins",
        lambda asins, cfg: {"B000000001": offer1, "B000000002": offer2},
    )
    message = fake_message(
        msg_id=501,
        text=(
            "عروض اليوم\n"
            "https://www.amazon.eg/dp/B000000001?th=1&psc=1&tag=other-21\n"
            "https://www.noon.com/egypt-en/some-product/N123/\n"
            "https://www.amazon.eg/dp/B000000002?language=ar_AE&tag=other-21\n"
            "https://t.me/Awfarlakeg"
        ),
        photo=True,
        file_size=1024,
    )
    client = FakeClient()

    offer_id = asyncio.run(
        process_message(
            client,
            message,
            "@Awfarlakeg",
            conn=conn,
            config=amazon_config,
            resolver=lambda url: None,
        )
    )

    assert offer_id is not None
    assert client.downloads == 1
    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert stored.image_path is not None
    assert stored.post_text == (
        "المنتج الأول\nلينك الشراء: https://www.amazon.eg/dp/B000000001?tag=ours-21\n\n"
        "المنتج الثاني\nلينك الشراء: https://www.amazon.eg/dp/B000000002?tag=ours-21"
    )
    assert "noon.com" not in stored.post_text
    assert "t.me" not in stored.post_text


def test_repeat_product_across_channels_ignored_within_24h_and_partial_multi_filtered(
    conn, amazon_config, monkeypatch
) -> None:
    offer1 = Offer(
        title="المنتج الأول",
        link="https://www.amazon.eg/dp/B000000001?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-r1",
        price=100.0,
        discount_pct=30.0,
        currency="EGP",
    )
    offer2 = Offer(
        title="المنتج الثاني",
        link="https://www.amazon.eg/dp/B000000002?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-r2",
        price=200.0,
        discount_pct=25.0,
        currency="EGP",
    )
    monkeypatch.setattr(listener, "lookup_by_asin", lambda asin, cfg: offer1 if asin == "B000000001" else offer2)
    monkeypatch.setattr(listener, "lookup_by_asins", lambda asins, cfg: {"B000000001": offer1, "B000000002": offer2})

    first_msg = fake_message(
        msg_id=601,
        text="عرض\nhttps://www.amazon.eg/dp/B000000001?tag=their-21",
    )
    first_id = asyncio.run(
        process_message(FakeClient(), first_msg, "@deals_me", conn=conn, config=amazon_config)
    )
    assert first_id is not None

    # Same product from another channel within 24h is ignored.
    dup_msg = fake_message(
        msg_id=602,
        text="نفس العرض\nhttps://www.amazon.eg/dp/B000000001?language=ar_AE&psc=1",
    )
    assert asyncio.run(
        process_message(FakeClient(), dup_msg, "@Awfarlakeg", conn=conn, config=amazon_config)
    ) is None

    # Multi-product post with 1 already-posted ASIN and 1 new ASIN posts only the new one.
    partial_msg = fake_message(
        msg_id=603,
        text=(
            "https://www.amazon.eg/dp/B000000001?tag=their-21\n"
            "https://www.amazon.eg/dp/B000000002?tag=their-21"
        ),
    )
    partial_id = asyncio.run(
        process_message(FakeClient(), partial_msg, "@Awfarlakeg", conn=conn, config=amazon_config)
    )
    assert partial_id is not None
    stored = db.get_offer(conn, partial_id)
    assert stored.link == "https://www.amazon.eg/dp/B000000002?tag=ours-21"
    assert stored.post_text is None


def test_repeat_product_allowed_again_after_24h(conn, amazon_config, monkeypatch) -> None:
    from app.utils import hours_ago_iso

    offer1 = Offer(
        title="المنتج الأول",
        link="https://www.amazon.eg/dp/B000000001?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-24h",
        price=100.0,
        discount_pct=30.0,
        currency="EGP",
    )
    monkeypatch.setattr(listener, "lookup_by_asin", lambda asin, cfg: offer1)

    first_id = asyncio.run(
        process_message(
            FakeClient(),
            fake_message(msg_id=701, text="https://www.amazon.eg/dp/B000000001"),
            "@deals_me",
            conn=conn,
            config=amazon_config,
        )
    )
    assert first_id is not None

    conn.execute(
        "UPDATE offers SET created_at = ? WHERE id = ?",
        (hours_ago_iso(25), first_id),
    )
    conn.commit()

    second_id = asyncio.run(
        process_message(
            FakeClient(),
            fake_message(msg_id=702, text="https://www.amazon.eg/dp/B000000001"),
            "@Awfarlakeg",
            conn=conn,
            config=amazon_config,
        )
    )
    assert second_id is not None
    assert second_id != first_id


def test_non_amazon_only_post_is_ignored_without_fallback_search(
    conn, amazon_config, monkeypatch
) -> None:
    called = False

    def fail_if_called(*a, **k):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(listener, "fallback_by_title", fail_if_called)
    message = fake_message(
        msg_id=801,
        text="Great deal on Noon\nhttps://www.noon.com/egypt-en/item/123/\nhttps://unknown.example/abc",
    )
    offer_id = asyncio.run(
        process_message(
            FakeClient(),
            message,
            "@Awfarlakeg",
            conn=conn,
            config=amazon_config,
            resolver=lambda url: None,
        )
    )
    assert offer_id is None
    assert called is False


def test_yo_ayman_shortener_multilink_keeps_all_products_and_does_not_cooldown_host(
    conn, amazon_config, monkeypatch
) -> None:
    from app.products import ProductLookupError

    listener._foreign_domain_failures.clear()

    redirect_map = {
        "https://a.y-ay.com/rrMnP7": "https://www.amazon.eg/dp/B000000001?tag=their-21",
        "https://a.y-ay.com/qapy6X": "https://www.amazon.eg/dp/B000000002?tag=their-21",
        "https://a.y-ay.com/LiBYKw": "https://www.amazon.eg/dp/B000000003?tag=their-21",
        # Non-product promo link on the same shortener domain:
        "https://a.y-ay.com/3dgrV5": "https://www.amazon.eg/promotion/psp/A123",
    }

    # Only item 1 comes back from Creators API; item 2 comes from HTML; item 3 falls back to source text.
    api_item1 = Offer(
        title="هاند ووش فريدا 2 لتر",
        link="https://www.amazon.eg/dp/B000000001?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-ay-1",
        price=124.0,
        discount_pct=25.0,
        currency="EGP",
    )
    monkeypatch.setattr(listener, "lookup_by_asins", lambda asins, cfg: {"B000000001": api_item1})

    def fake_html(url, **kwargs):
        if "B000000002" in url:
            return "منعم ومعطر ملابس نسيم الربيع 4 لتر"
        raise ProductLookupError("503")

    monkeypatch.setattr(listener, "fetch_product_title", fake_html)

    text = (
        "هاند ووش برائحة جوز الهند 2 لتر من Frida ب 124 جنيه\n"
        "لينك الشراء: https://a.y-ay.com/rrMnP7\n\n"
        "- منعم ومعطر ملابس نسيم الربيع 4 لتر من Frida ب 155 جنيه\n"
        "لينك الشراء: https://a.y-ay.com/qapy6X\n\n"
        "- منعم ومعطر ملابس جاردينيا 2 لتر من Frida ب 87 جنيه\n"
        "لينك الشراء: https://a.y-ay.com/LiBYKw\n\n"
        "» خصم 15% عند شراء قطعتين: https://a.y-ay.com/3dgrV5"
    )
    msg1 = fake_message(msg_id=901, text=text, photo=True, file_size=1024)
    client = FakeClient()

    offer_id = asyncio.run(
        process_message(
            client,
            msg1,
            "@Yo_Ayman",
            conn=conn,
            config=amazon_config,
            resolver=redirect_map.get,
        )
    )
    assert offer_id is not None
    assert client.downloads == 1
    assert "a.y-ay.com" not in listener._foreign_domain_failures

    stored = db.get_offer(conn, offer_id)
    assert stored is not None
    assert stored.post_text is not None
    assert "هاند ووش فريدا 2 لتر\nلينك الشراء: https://www.amazon.eg/dp/B000000001?tag=ours-21" in stored.post_text
    assert "منعم ومعطر ملابس نسيم الربيع 4 لتر\nلينك الشراء: https://www.amazon.eg/dp/B000000002?tag=ours-21" in stored.post_text
    assert "منعم ومعطر ملابس جاردينيا 2 لتر من Frida ب 87 جنيه\nلينك الشراء: https://www.amazon.eg/dp/B000000003?tag=ours-21" in stored.post_text
    assert "a.y-ay.com" not in stored.post_text
    assert "promotion" not in stored.post_text

    # A second post seconds later on the same shortener must still resolve.
    second_redirect = {"https://a.y-ay.com/next1": "https://www.amazon.eg/dp/B000000004?tag=their-21"}
    api_item4 = Offer(
        title="المنتج الرابع",
        link="https://www.amazon.eg/dp/B000000004?tag=ours-21",
        source_type=SOURCE_AMAZON,
        content_hash="api-ay-4",
        price=99.0,
        currency="EGP",
    )
    monkeypatch.setattr(listener, "lookup_by_asin", lambda asin, cfg: api_item4)
    msg2 = fake_message(msg_id=902, text="منتج جديد\nhttps://a.y-ay.com/next1")
    assert asyncio.run(
        process_message(
            FakeClient(),
            msg2,
            "@Yo_Ayman",
            conn=conn,
            config=amazon_config,
            resolver=second_redirect.get,
        )
    ) is not None