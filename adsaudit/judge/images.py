"""Images for Jev requests (experimental TypeSafe feature, docs.typesafe.ai/images, checked 2026-10-17).

Jev accepts still PNG and JPEG images in a top-level `assets` map, referenced by key from the
state, instructions or criteria. Images outside the documented limits are rejected by the API,
not resized, so they are checked here first. Resizing is the media stage's job
(`adsaudit.imaging.prepare`).

Error messages name the limit that failed and never include image bytes.
"""

from __future__ import annotations

import base64
import hashlib
import struct
from dataclasses import dataclass, field
from pathlib import Path

from adsaudit.judge.client import JevValidationError

IMAGES_HEADER = ("TypeSafe-Danger-Zone-Images", "true")

MAX_FILE_BYTES = 16 * 1024 * 1024
MIN_SIDE, MAX_SIDE = 280, 1568
MIN_PIXELS, MAX_PIXELS = 78_400, 2_458_624
MAX_KEY_BYTES = 1024
MAX_TOTAL_KEY_BYTES = 65_536

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"
# JPEG start-of-frame markers carry the image size; C4 (DHT), C8 (JPG) and CC (DAC) are not frames.
_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


@dataclass(frozen=True)
class ImageAsset:
    format: str  # "png" or "jpg"
    data: bytes = field(repr=False)
    sha256: str
    width: int
    height: int

    @classmethod
    def from_bytes(cls, data: bytes) -> "ImageAsset":
        if not isinstance(data, (bytes, bytearray)):
            raise JevValidationError(f"image data must be bytes, got {type(data).__name__}")
        data = bytes(data)
        if len(data) > MAX_FILE_BYTES:
            raise JevValidationError(f"image is larger than {MAX_FILE_BYTES} bytes (16 MiB)")
        if data.startswith(_PNG_MAGIC):
            fmt = "png"
            width, height = _png_size(data)
            if _png_is_animated(data):
                raise JevValidationError("animated PNG images are not accepted; send a still image")
        elif data.startswith(_JPEG_MAGIC):
            fmt = "jpg"
            width, height = _jpeg_size(data)
        else:
            raise JevValidationError("image must be PNG or JPEG")
        _check_dimensions(width, height)
        return cls(format=fmt, data=data, sha256=hashlib.sha256(data).hexdigest(), width=width, height=height)

    @classmethod
    def from_path(cls, path: str | Path) -> "ImageAsset":
        path = Path(path)
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise JevValidationError(f"image file can't be read: {type(exc).__name__}") from None
        if size > MAX_FILE_BYTES:
            raise JevValidationError(f"image is larger than {MAX_FILE_BYTES} bytes (16 MiB)")
        return cls.from_bytes(path.read_bytes())

    def to_api(self) -> dict:
        return {"type": "image", "format": self.format, "data_base64": base64.b64encode(self.data).decode("ascii")}


def _check_dimensions(width: int, height: int) -> None:
    if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
        raise JevValidationError(
            f"image is {width}x{height}; each side must be {MIN_SIDE}-{MAX_SIDE} px (resize it in the media stage)"
        )
    if not MIN_PIXELS <= width * height <= MAX_PIXELS:
        raise JevValidationError(
            f"image has {width * height} pixels; total must be {MIN_PIXELS}-{MAX_PIXELS}"
        )


def _png_size(data: bytes) -> tuple[int, int]:
    # Signature (8) + IHDR length (4) + "IHDR" (4) + width (4) + height (4).
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise JevValidationError("PNG image is truncated or has no IHDR header")
    return struct.unpack(">II", data[16:24])


def _png_is_animated(data: bytes) -> bool:
    """True if an acTL chunk appears before the first IDAT (APNG)."""
    pos = 8
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        if ctype == b"acTL":
            return True
        if ctype in (b"IDAT", b"IEND"):
            return False
        pos += 12 + length
    return False


def _jpeg_size(data: bytes) -> tuple[int, int]:
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            raise JevValidationError("JPEG image is malformed (bad marker)")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        if marker in (0x01, *range(0xD0, 0xD8)):  # standalone markers, no length
            pos += 2
            continue
        if marker in (0xD9, 0xDA):  # end of image / start of scan before any frame header
            break
        (length,) = struct.unpack(">H", data[pos + 2:pos + 4])
        if marker in _JPEG_SOF:
            if pos + 9 > len(data):
                break
            height, width = struct.unpack(">HH", data[pos + 5:pos + 9])
            return width, height
        pos += 2 + length
    raise JevValidationError("JPEG image has no frame header with a size")


def check_asset_keys(assets: dict[str, ImageAsset], referenced_text: str) -> None:
    """Key byte limits, and every key must appear in the serialized state/instructions/criteria."""
    total = 0
    for key in assets:
        if not isinstance(key, str) or not key:
            raise JevValidationError("asset keys must be non-empty strings")
        size = len(key.encode("utf-8"))
        if size > MAX_KEY_BYTES:
            raise JevValidationError(f"asset key is {size} bytes; the limit is {MAX_KEY_BYTES}")
        total += size
        if not isinstance(assets[key], ImageAsset):
            raise JevValidationError(f"asset {key!r} must be an ImageAsset")
        if key not in referenced_text:
            raise JevValidationError(f"asset {key!r} is not referenced in the state, instructions or criteria")
    if total > MAX_TOTAL_KEY_BYTES:
        raise JevValidationError(f"asset keys total {total} bytes; the limit is {MAX_TOTAL_KEY_BYTES}")


# --- image references in element payloads --------------------------------------------------------
# An element payload points at a prepared image as "img-<sha256 of the prepared JPEG>"; the media
# stage stores that file at <workspace>/media/<sha[:2]>/<sha>.jpg. Content-addressed, so a changed
# image is a changed payload (and gets re-judged), and the same image is cached once.

import re as _re

IMAGE_REF_PREFIX = "img-"
_IMAGE_REF = _re.compile(r"img-([0-9a-f]{64})")


def image_ref(sha256: str) -> str:
    if not _re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
        raise ValueError("image_ref needs a lowercase hex sha256")
    return IMAGE_REF_PREFIX + sha256


def image_refs(state) -> list[str]:
    """Every image reference used as a whole string value anywhere in the state, in order, unique."""
    found: list[str] = []

    def walk(node):
        if isinstance(node, str):
            if _IMAGE_REF.fullmatch(node) and node not in found:
                found.append(node)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(state)
    return found


def prepared_image_file(ws_root: Path, ref: str) -> Path:
    sha = ref[len(IMAGE_REF_PREFIX):]
    return Path(ws_root) / "media" / sha[:2] / f"{sha}.jpg"


def load_assets(ws_root: Path, state) -> dict[str, ImageAsset]:
    """The ImageAssets a state references, loaded from the workspace's prepared media."""
    return {ref: ImageAsset.from_path(prepared_image_file(ws_root, ref)) for ref in image_refs(state)}
