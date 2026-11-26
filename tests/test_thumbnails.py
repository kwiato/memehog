"""Thumbnails: same pictures as before, without full-resolution copies."""
from __future__ import annotations

import io

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageStat

from memehog.core import crawler
from memehog.core.media import THUMB_SIZE, make_thumbnail


def _picture(mode: str, size: tuple[int, int]) -> Image.Image:
    img = Image.new("RGB", size, (30, 120, 200))
    draw = ImageDraw.Draw(img)
    w, h = size
    for i in range(0, w, max(1, w // 12)):
        draw.line([(i, 0), (w - i, h)], fill=(250, 200, 20), width=max(2, w // 60))
    draw.ellipse([w // 4, h // 4, w * 3 // 4, h * 3 // 4], fill=(200, 30, 60))
    if mode == "RGB":
        return img
    if mode == "RGBA":
        rgba = img.convert("RGBA")
        rgba.putalpha(Image.linear_gradient("L").resize(size))
        return rgba
    if mode == "P":
        return img.convert("P", palette=Image.Palette.ADAPTIVE)
    return img.convert(mode)


def _encode(img: Image.Image, fmt: str) -> bytes:
    buf = io.BytesIO()
    img.save(buf, fmt, **({"quality": 92} if fmt == "JPEG" else {}))
    return buf.getvalue()


def _old_thumbnail(data: bytes, size: int) -> Image.Image:
    """The pre-optimisation algorithm (convert first, then shrink), saved
    and re-read as JPEG q85 exactly like the real thumbnail."""
    with Image.open(io.BytesIO(data)) as img:
        img = img.convert("RGB")
        img.thumbnail((size, size))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
    out = Image.open(io.BytesIO(buf.getvalue()))
    out.load()
    return out


def _mean_diff(a: Image.Image, b: Image.Image) -> float:
    return max(ImageStat.Stat(ImageChops.difference(a, b)).mean)


CASES = [
    ("RGB", "JPEG", (3000, 2000)),
    ("L", "JPEG", (1600, 2400)),
    ("CMYK", "JPEG", (1200, 900)),
    ("RGB", "PNG", (1400, 1000)),
    ("RGBA", "PNG", (1000, 1000)),
    ("P", "GIF", (800, 600)),
    ("RGB", "JPEG", (300, 200)),   # already small: no upscaling
]


@pytest.mark.parametrize("mode, fmt, size", CASES)
def test_thumbnail_matches_old_output(tmp_path, mode, fmt, size):
    data = _encode(_picture(mode, size), fmt)
    src = tmp_path / f"src.{fmt.lower()}"
    src.write_bytes(data)
    dst = tmp_path / "thumbs" / "t.jpg"

    assert make_thumbnail(src, dst, "image")

    with Image.open(dst) as new:
        new.load()
        old = _old_thumbnail(data, THUMB_SIZE)
        assert new.format == "JPEG" and new.mode == "RGB"
        assert new.size == old.size
        assert max(new.size) == min(THUMB_SIZE, max(size))
        diff = _mean_diff(new, old)
        if mode in ("RGBA", "P"):
            assert diff == 0  # untouched path: byte-for-byte the same picture
        else:
            assert diff < 3, diff  # visually identical (0–255 scale)


def test_big_jpeg_is_never_converted_at_full_size(tmp_path, monkeypatch):
    data = _encode(_picture("RGB", (4000, 3000)), "JPEG")
    src = tmp_path / "big.jpg"
    src.write_bytes(data)
    decoded: list[tuple[int, int]] = []
    converted: list[tuple[int, int]] = []
    real_load, real_convert = Image.Image.load, Image.Image.convert

    def spy_load(self):
        out = real_load(self)
        decoded.append(self.size)
        return out

    def spy_convert(self, *a, **kw):
        converted.append(self.size)
        return real_convert(self, *a, **kw)

    monkeypatch.setattr(Image.Image, "load", spy_load)
    monkeypatch.setattr(Image.Image, "convert", spy_convert)
    assert make_thumbnail(src, tmp_path / "t.jpg", "image")
    # libjpeg decoded at reduced scale, nothing touched 4000×3000 pixels.
    assert decoded and max(w for w, _ in decoded) <= 2000
    assert all(w <= 2000 for w, _ in converted)


def test_unreadable_image_returns_false(tmp_path):
    src = tmp_path / "bad.jpg"
    src.write_bytes(b"not an image")
    assert make_thumbnail(src, tmp_path / "t.jpg", "image") is False


@pytest.mark.parametrize("mode, fmt", [("RGB", "JPEG"), ("RGBA", "PNG"), ("P", "GIF")])
def test_crawler_thumb_and_hash_unchanged(mode, fmt):
    from memehog.core.phash import dhash_image

    data = _encode(_picture(mode, (1800, 1200)), fmt)
    thumb, phash = crawler._thumb_and_hash(data)
    with Image.open(io.BytesIO(data)) as img:
        assert phash == dhash_image(img)  # hash still from the full image
    with Image.open(io.BytesIO(thumb)) as t:
        t.load()
        old = _old_thumbnail(data, crawler.CAND_THUMB_SIZE)
        assert t.size == old.size and t.mode == "RGB"
        assert _mean_diff(t, old) < 3


def test_crawler_thumb_and_hash_unreadable():
    assert crawler._thumb_and_hash(b"garbage") is None
