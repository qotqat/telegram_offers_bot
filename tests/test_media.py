"""Offline unit tests for Pillow watermark cropping and JPEG compression."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from app.media import CropSpec, ImageProcessError, process_image


def _make_striped_image(path: Path, size: tuple[int, int] = (400, 300), *, mode: str = "RGB", fmt: str = "PNG") -> Path:
    """Create an image with a bright red bottom 10% strip (simulating a watermark)."""
    width, height = size
    if mode == "RGBA":
        img = Image.new("RGBA", size, (255, 255, 255, 0))
    else:
        img = Image.new("RGB", size, (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle((0, 0, width, int(height * 0.9) - 1), fill=(240, 240, 240) if mode == "RGB" else (240, 240, 240, 255))
    draw.rectangle((0, int(height * 0.9), width, height), fill=(220, 20, 20) if mode == "RGB" else (220, 20, 20, 255))
    img.save(path, format=fmt)
    return path


def test_crops_bottom_watermark_and_outputs_jpeg(tmp_path: Path) -> None:
    target = tmp_path / "shot.jpg"
    _make_striped_image(target, size=(400, 300), fmt="PNG")

    result = process_image(target, max_bytes=1024 * 1024, crop=CropSpec(bottom_pct=10.0))

    assert result == target
    assert not (tmp_path / "shot.jpg.tmp").exists()
    with Image.open(target) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert out.size == (400, 270)
        # Bottom-left watermark strip was removed; remaining bottom pixel is light gray.
        r, g, b = out.getpixel((10, 265))
        assert r > 200 and g > 200 and b > 200


def test_crops_all_four_edges(tmp_path: Path) -> None:
    target = tmp_path / "edges.jpg"
    _make_striped_image(target, size=(500, 400), fmt="JPEG")

    process_image(
        target,
        max_bytes=1024 * 1024,
        crop=CropSpec(top_pct=5.0, bottom_pct=10.0, left_pct=4.0, right_pct=6.0),
    )

    with Image.open(target) as out:
        # 500 - 20 - 30 = 450; 400 - 20 - 40 = 340
        assert out.size == (450, 340)


def test_rgba_png_flattens_transparency_onto_white(tmp_path: Path) -> None:
    target = tmp_path / "alpha.jpg"
    _make_striped_image(target, size=(200, 200), mode="RGBA", fmt="PNG")

    process_image(target, max_bytes=1024 * 1024, crop=CropSpec(bottom_pct=10.0))

    with Image.open(target) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        r, g, b = out.getpixel((10, 10))
        assert r > 220 and g > 220 and b > 220


def test_large_noisy_png_is_compressed_under_max_bytes(tmp_path: Path) -> None:
    target = tmp_path / "large.jpg"
    raw_bytes = os.urandom(1800 * 1400 * 3)
    img = Image.frombytes("RGB", (1800, 1400), raw_bytes)
    img.save(target, format="PNG")
    assert target.stat().st_size > 200_000

    limit = 150_000
    process_image(target, max_bytes=limit, crop=CropSpec(bottom_pct=10.0))

    assert target.stat().st_size <= limit
    assert not (tmp_path / "large.jpg.tmp").exists()


def test_corrupt_bytes_fail_when_crop_requested_but_pass_empty_crop_under_limit(tmp_path: Path) -> None:
    dummy = tmp_path / "dummy.jpg"
    dummy.write_bytes(b"jpeg-bytes")

    assert process_image(dummy, max_bytes=1024, crop=CropSpec()) == dummy
    assert dummy.read_bytes() == b"jpeg-bytes"

    with pytest.raises(ImageProcessError, match="not a readable image"):
        process_image(dummy, max_bytes=1024, crop=CropSpec(bottom_pct=10.0))


def test_tiny_cropped_result_raises(tmp_path: Path) -> None:
    tiny = tmp_path / "tiny.jpg"
    _make_striped_image(tiny, size=(40, 40), fmt="PNG")

    with pytest.raises(ImageProcessError, match="too small"):
        process_image(tiny, max_bytes=1024 * 1024, crop=CropSpec(bottom_pct=30.0))
