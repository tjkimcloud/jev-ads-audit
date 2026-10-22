"""adsaudit.imaging.prepare: decode safely, normalise to Jev's image limits, thumbnail, dHash."""

from __future__ import annotations

import hashlib
import io
import struct
import zlib

import pytest
from PIL import Image

from adsaudit.imaging import prepare as prep
from adsaudit.imaging.prepare import (
    JEV_MAX_BYTES,
    JEV_MAX_PIXELS,
    JEV_MAX_SIDE,
    JEV_MIN_PIXELS,
    JEV_MIN_SIDE,
    THUMB_MAX_SIDE,
    PrepareError,
    dhash,
    prepare_image,
)
from tests.media_fakes import image_bytes


def assert_within_jev_limits(data: bytes) -> Image.Image:
    assert len(data) <= JEV_MAX_BYTES
    im = Image.open(io.BytesIO(data))
    assert im.format == "JPEG" and im.mode == "RGB"
    w, h = im.size
    assert JEV_MIN_SIDE <= w <= JEV_MAX_SIDE and JEV_MIN_SIDE <= h <= JEV_MAX_SIDE, (w, h)
    assert JEV_MIN_PIXELS <= w * h <= JEV_MAX_PIXELS, (w, h)
    im.load()
    return im


def test_jev_limits_are_the_documented_ones():
    assert (JEV_MIN_SIDE, JEV_MAX_SIDE) == (280, 1568)
    assert (JEV_MIN_PIXELS, JEV_MAX_PIXELS) == (78_400, 2_458_624)
    assert JEV_MAX_BYTES == 16 * 1024 * 1024


@pytest.mark.parametrize(
    "size",
    [(1, 1), (10, 10), (279, 281), (280, 280), (300, 250), (728, 90), (320, 50), (970, 250), (1200, 628),
     (1080, 1080), (1080, 1350), (1568, 1568), (1569, 1568), (1600, 900), (4000, 3000), (5000, 5000),
     (10_000, 10), (10, 10_000), (1, 2000), (3000, 100), (1567, 50), (50, 1567), (2000, 281)],
)
def test_every_output_is_within_jev_limits(size):
    out = prepare_image(image_bytes(size=size))
    im = assert_within_jev_limits(out.data)
    assert (out.prepared_width, out.prepared_height) == im.size
    assert (out.width, out.height) == size  # the source's own dimensions
    th = Image.open(io.BytesIO(out.thumb))
    assert th.format == "JPEG" and max(th.size) <= THUMB_MAX_SIDE


def test_large_image_is_downscaled_keeping_aspect():
    out = prepare_image(image_bytes(size=(4000, 3000), fmt="JPEG"))
    assert (out.prepared_width, out.prepared_height) == (1568, 1176)


def test_small_image_is_upscaled_keeping_aspect():
    out = prepare_image(image_bytes(size=(140, 200)))
    assert (out.prepared_width, out.prepared_height) == (280, 400)


def test_in_range_image_keeps_its_size():
    out = prepare_image(image_bytes(size=(1200, 628), fmt="JPEG"))
    assert (out.prepared_width, out.prepared_height) == (1200, 628)


def test_banner_is_scaled_then_padded_on_white():
    out = prepare_image(image_bytes(size=(728, 90), color=(0, 0, 0)))
    im = assert_within_jev_limits(out.data)
    assert im.size == (1568, 280)
    assert im.getpixel((784, 2)) == pytest.approx((255, 255, 255), abs=3)  # padding band
    assert im.getpixel((784, 140)) == pytest.approx((0, 0, 0), abs=3)  # the banner itself
    assert out.aspect_ratio == round(728 / 90, 4)  # the creative's aspect, not the padded one


def test_alpha_is_flattened_on_white():
    out = prepare_image(image_bytes(size=(400, 400), mode="RGBA", color=(255, 0, 0, 0)))
    im = assert_within_jev_limits(out.data)
    assert im.getpixel((200, 200)) == pytest.approx((255, 255, 255), abs=3)


def test_palette_transparency_is_flattened_on_white():
    im = Image.new("P", (400, 400), 0)
    im.putpalette([0, 0, 0] * 256)
    buf = io.BytesIO()
    im.save(buf, format="PNG", transparency=0)
    out = prepare_image(buf.getvalue())
    assert assert_within_jev_limits(out.data).getpixel((10, 10)) == pytest.approx((255, 255, 255), abs=3)


def test_animated_gif_uses_first_frame():
    frames = [Image.new("RGB", (400, 400), c) for c in ((255, 0, 0), (0, 0, 255), (0, 255, 0))]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    out = prepare_image(buf.getvalue())
    r, g, b = assert_within_jev_limits(out.data).getpixel((200, 200))
    assert r > 200 and g < 50 and b < 50


def test_webp_and_cmyk_jpeg_inputs():
    assert_within_jev_limits(prepare_image(image_bytes(fmt="WEBP")).data)
    assert_within_jev_limits(prepare_image(image_bytes(fmt="JPEG", mode="CMYK", color=(0, 0, 0, 0))).data)


def _png_claiming_size(width: int, height: int) -> bytes:
    """A tiny valid PNG whose header claims width x height: a decompression bomb's signature."""
    data = bytearray(image_bytes(size=(1, 1)))
    ihdr = 8  # chunk length (4) + type (4) start here
    body = bytearray(data[ihdr + 8: ihdr + 8 + 13])
    body[0:8] = struct.pack(">II", width, height)
    data[ihdr + 8: ihdr + 8 + 13] = body
    data[ihdr + 8 + 13: ihdr + 8 + 17] = struct.pack(">I", zlib.crc32(b"IHDR" + bytes(body)) & 0xFFFFFFFF)
    return bytes(data)


@pytest.mark.parametrize("size", [(20_000, 20_000), (8_000, 8_000)])
def test_decompression_bomb_refused_before_decoding(size):
    with pytest.raises(PrepareError) as e:
        prepare_image(_png_claiming_size(*size))
    assert "too many pixels" in str(e.value)


def test_pixel_cap_is_ours_not_only_pillows():
    assert prep.MAX_SOURCE_PIXELS < Image.MAX_IMAGE_PIXELS


@pytest.mark.parametrize("data", [b"", b"not an image", image_bytes()[:40], b"BM" + b"\0" * 100])
def test_undecodable_input_raises_prepare_error(data):
    with pytest.raises(PrepareError):
        prepare_image(data)


def test_bmp_is_not_accepted_even_though_pillow_reads_it():
    with pytest.raises(PrepareError):
        prepare_image(image_bytes(fmt="BMP"))


def test_output_is_deterministic_and_hash_matches():
    src = image_bytes(size=(900, 700), fmt="JPEG")
    a, b = prepare_image(src), prepare_image(src)
    assert a.data == b.data and a.sha256 == b.sha256 == hashlib.sha256(a.data).hexdigest()
    assert a.phash == b.phash


def test_dhash_is_64_bit_hex_and_tracks_similarity():
    art = Image.effect_mandelbrot((512, 512), (-2.0, -1.5, 1.0, 1.5), 100).convert("RGB")
    mirrored = art.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    h1, h2, h3 = dhash(art), dhash(art.resize((300, 300))), dhash(mirrored)
    assert len(h1) == 16 and int(h1, 16) >= 0
    distance = lambda x, y: bin(int(x, 16) ^ int(y, 16)).count("1")  # noqa: E731
    assert distance(h1, h2) <= 4 < distance(h1, h3)
