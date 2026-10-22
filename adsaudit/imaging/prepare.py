"""Turn downloaded image bytes into an image Jev accepts, plus a thumbnail and a perceptual hash.

Jev's image input (experimental) takes PNG or JPEG stills with each side 280-1568 px, 78,400 to
2,458,624 pixels in all, and at most 16 MiB; it rejects anything else rather than resizing. So:

- Decode with Pillow, only as PNG, JPEG, WebP or GIF. A header claiming more than
  MAX_SOURCE_PIXELS is refused before any pixel is decoded (decompression bombs), and Pillow's own
  DecompressionBombWarning/Error are treated as refusals too.
- First frame only (animated GIF/WebP); EXIF orientation applied; converted to RGB with any
  transparency flattened on white.
- Scaled (aspect kept) so the longest side is at most 1568 (which also keeps pixels within
  2,458,624), or scaled up so the shortest side reaches 280 without the longest passing 1568.
  A very elongated image (aspect above 5.6, e.g. a 728x90 banner) can't satisfy both, so after
  scaling its short side is padded on white to 280.
- Saved as JPEG quality 88 with no metadata; the output is deterministic for the same input.
- Thumbnail: longest side at most THUMB_MAX_SIDE, JPEG.
- phash: 64-bit dHash of the prepared image, 16 hex characters.

`width`, `height` and `aspect_ratio` describe the source creative (first frame, after EXIF
orientation), not the prepared file: the prepared file may be scaled or padded, and its own size
is in `prepared_width` / `prepared_height`.
"""

from __future__ import annotations

import hashlib
import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps

JEV_MIN_SIDE = 280
JEV_MAX_SIDE = 1568
JEV_MIN_PIXELS = 78_400
JEV_MAX_PIXELS = 2_458_624
JEV_MAX_BYTES = 16 * 1024 * 1024
MAX_SOURCE_PIXELS = 40_000_000  # ~6300 x 6300; ad images are far smaller
THUMB_MAX_SIDE = 400
JPEG_QUALITY = 88
THUMB_QUALITY = 80
INPUT_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")
WHITE = (255, 255, 255)


class PrepareError(Exception):
    """The bytes can't be turned into a Jev image (not decodable, unsupported, too many pixels)."""


@dataclass(frozen=True)
class PreparedImage:
    data: bytes  # JPEG within Jev's limits
    sha256: str  # of data
    thumb: bytes  # JPEG
    phash: str  # 64-bit dHash, hex
    width: int  # source creative
    height: int
    aspect_ratio: float
    prepared_width: int
    prepared_height: int


def dhash(im: Image.Image) -> str:
    """64-bit difference hash: grayscale 9x8, one bit per horizontally adjacent pair."""
    small = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = small.load()
    bits = 0
    for y in range(8):
        for x in range(8):
            bits = (bits << 1) | (1 if px[x, y] > px[x + 1, y] else 0)
    return f"{bits:016x}"


def _decode_first_frame(data: bytes) -> Image.Image:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            im = Image.open(io.BytesIO(data), formats=INPUT_FORMATS)
            w, h = im.size
            if w < 1 or h < 1 or w * h > MAX_SOURCE_PIXELS:
                raise PrepareError(f"too many pixels ({w}x{h}); limit {MAX_SOURCE_PIXELS:,}")
            im.seek(0)
            im.load()
            im = ImageOps.exif_transpose(im)
    except PrepareError:
        raise
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise PrepareError("too many pixels (decompression bomb)") from None
    except Exception as e:  # UnidentifiedImageError, truncated data, decoder errors
        raise PrepareError(f"could not decode image ({type(e).__name__})") from None
    return im


def _to_rgb(im: Image.Image) -> Image.Image:
    if im.mode == "P" and "transparency" in im.info:
        im = im.convert("RGBA")
    if im.mode in ("RGBA", "LA", "PA", "RGBa", "La"):
        rgba = im.convert("RGBA")
        flat = Image.new("RGB", rgba.size, WHITE)
        flat.paste(rgba, mask=rgba.getchannel("A"))
        return flat
    return im.convert("RGB")


def fit_size(width: int, height: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """(scaled size, canvas size) for a width x height source within Jev's limits."""
    long_side, short_side = max(width, height), min(width, height)
    if long_side > JEV_MAX_SIDE:
        scale = JEV_MAX_SIDE / long_side
    elif short_side < JEV_MIN_SIDE:
        scale = min(JEV_MIN_SIDE / short_side, JEV_MAX_SIDE / long_side)
    else:
        scale = 1.0
    w = min(JEV_MAX_SIDE, max(1, round(width * scale)))
    h = min(JEV_MAX_SIDE, max(1, round(height * scale)))
    return (w, h), (max(w, JEV_MIN_SIDE), max(h, JEV_MIN_SIDE))


def _jpeg(im: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def prepare_image(data: bytes) -> PreparedImage:
    src = _to_rgb(_decode_first_frame(data))
    width, height = src.size
    (w, h), (cw, ch) = fit_size(width, height)
    im = src if (w, h) == src.size else src.resize((w, h), Image.Resampling.LANCZOS)
    if (cw, ch) != (w, h):
        canvas = Image.new("RGB", (cw, ch), WHITE)
        canvas.paste(im, ((cw - w) // 2, (ch - h) // 2))
        im = canvas

    out = _jpeg(im, JPEG_QUALITY)
    # The guarantees Jev needs; fit_size makes them hold, this keeps them from silently breaking.
    if not (
        JEV_MIN_SIDE <= cw <= JEV_MAX_SIDE and JEV_MIN_SIDE <= ch <= JEV_MAX_SIDE
        and JEV_MIN_PIXELS <= cw * ch <= JEV_MAX_PIXELS and len(out) <= JEV_MAX_BYTES
    ):
        raise PrepareError(f"prepared image {cw}x{ch} ({len(out)} bytes) is outside Jev's limits")

    thumb = im.copy()
    thumb.thumbnail((THUMB_MAX_SIDE, THUMB_MAX_SIDE), Image.Resampling.LANCZOS)
    return PreparedImage(
        data=out,
        sha256=hashlib.sha256(out).hexdigest(),
        thumb=_jpeg(thumb, THUMB_QUALITY),
        phash=dhash(im),
        width=width,
        height=height,
        aspect_ratio=round(width / height, 4),
        prepared_width=cw,
        prepared_height=ch,
    )

