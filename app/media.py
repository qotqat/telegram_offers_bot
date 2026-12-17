"""Image normalization, watermark cropping, and JPEG compression."""

from __future__ import annotations

import io
import os
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError


class ImageProcessError(Exception):
    """Raised when downloaded media cannot be cropped or encoded under max_bytes."""


@dataclass(frozen=True, slots=True)
class CropSpec:
    """Percentage insets (0..40) to trim from each image edge."""

    top_pct: float = 0.0
    bottom_pct: float = 0.0
    left_pct: float = 0.0
    right_pct: float = 0.0

    @property
    def is_empty(self) -> bool:
        return (
            self.top_pct <= 0.0
            and self.bottom_pct <= 0.0
            and self.left_pct <= 0.0
            and self.right_pct <= 0.0
        )

    @classmethod
    def from_tuple(cls, values: tuple[float, float, float, float]) -> "CropSpec":
        return cls(*values)


def _to_rgb(img: Image.Image) -> Image.Image:
    """Normalize orientation and flatten alpha transparency onto white."""
    transposed = ImageOps.exif_transpose(img)
    if transposed.mode in ("RGBA", "LA") or (
        transposed.mode == "P" and "transparency" in transposed.info
    ):
        rgba = transposed.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    if transposed.mode != "RGB":
        return transposed.convert("RGB")
    return transposed


def _apply_crop(img: Image.Image, crop: CropSpec) -> Image.Image:
    if crop.is_empty:
        return img
    width, height = img.size
    left = max(0, round(width * crop.left_pct / 100.0))
    right = max(0, round(width * crop.right_pct / 100.0))
    top = max(0, round(height * crop.top_pct / 100.0))
    bottom = max(0, round(height * crop.bottom_pct / 100.0))
    new_width = width - left - right
    new_height = height - top - bottom
    if new_width < 32 or new_height < 32:
        raise ImageProcessError(
            f"cropped dimensions too small ({new_width}x{new_height})"
        )
    return img.crop((left, top, width - right, height - bottom))


def _encode_jpeg_under_limit(img: Image.Image, max_bytes: int) -> bytes:
    for quality in (88, 78, 68, 55):
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality, optimize=True)
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data

    width, height = img.size
    for max_dim in (1600, 1280, 960, 720):
        if max(width, height) > max_dim:
            resized = img.copy()
            resized.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        else:
            resized = img
        for quality in (80, 68, 55):
            buf = io.BytesIO()
            resized.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data

    raise ImageProcessError(f"processed image exceeds max_bytes ({max_bytes})")


def process_image(
    path: Path,
    *,
    max_bytes: int,
    crop: CropSpec = CropSpec(),
) -> Path:
    """Crop watermarks and re-encode an image as a JPEG under ``max_bytes``."""
    try:
        with Image.open(path) as raw:
            rgb = _to_rgb(raw)
    except (UnidentifiedImageError, OSError) as exc:
        if crop.is_empty:
            try:
                if path.stat().st_size <= max_bytes:
                    return path
            except OSError:
                pass
        raise ImageProcessError("file is not a readable image") from exc

    cropped = _apply_crop(rgb, crop)
    encoded = _encode_jpeg_under_limit(cropped, max_bytes)

    tmp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp_path.write_bytes(encoded)
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return path


__all__ = ["CropSpec", "ImageProcessError", "process_image"]
