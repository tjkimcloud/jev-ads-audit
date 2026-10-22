import base64
import json
import struct
import zlib
from unittest.mock import MagicMock, patch

import pytest
import requests

from adsaudit.cache import DiskCache
from adsaudit.judge import client
from adsaudit.judge.images import IMAGES_HEADER, ImageAsset
from adsaudit.stages.judge import TOKEN_FIT, estimate_image_tokens, estimate_tokens

POST = "adsaudit.judge.client.requests.post"
KEY = "test-fake-key-not-real-0123"
Q = {"q": {"type": "noul", "instructions": "Is the left half of `img` red?"}}


def png(width, height, *, animated=False, color=(255, 0, 0)):
    def chunk(ctype, payload):
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload))

    row = b"\x00" + bytes(color) * width
    raw = zlib.compress(row * height)
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    if animated:
        out += chunk(b"acTL", struct.pack(">II", 2, 0))
    return out + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def jpeg_header(width, height):
    """A minimal JPEG prefix: SOI, an APP0 segment, then a SOF0 frame header with the size."""
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(requests.sessions.Session, "request", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("network")))
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)


def _ok():
    r = MagicMock()
    r.status_code = 200
    r.headers = {}
    r.json.return_value = {"model": "jev-1.13.0", "answers": {"q": {"type": "noul", "noul": 0.9}},
                           "usage": {"input_tokens": 1500, "output_tokens": 0}}
    return r


# ---- ImageAsset -------------------------------------------------------------------------------

def test_png_and_jpeg_sizes_are_read_from_headers():
    p = ImageAsset.from_bytes(png(400, 300))
    assert (p.format, p.width, p.height) == ("png", 400, 300)
    j = ImageAsset.from_bytes(jpeg_header(800, 600))
    assert (j.format, j.width, j.height) == ("jpg", 800, 600)
    assert len(p.sha256) == 64


@pytest.mark.parametrize("w,h,why", [
    (1, 1, "each side"), (279, 400, "each side"), (400, 279, "each side"),
    (1569, 400, "each side"), (280, 280, "pixels"),  # 78,400 is the exact minimum: allowed below
])
def test_dimension_limits(w, h, why):
    if (w, h) == (280, 280):
        assert ImageAsset.from_bytes(jpeg_header(w, h)).width == 280
        return
    with pytest.raises(client.JevValidationError, match=why):
        ImageAsset.from_bytes(jpeg_header(w, h))


def test_largest_allowed_image():
    # The documented pixel bounds equal 280^2 and 1568^2, so the side limits are the binding ones.
    assert ImageAsset.from_bytes(jpeg_header(1568, 1568)).width == 1568


def test_animated_png_rejected():
    with pytest.raises(client.JevValidationError, match="animated"):
        ImageAsset.from_bytes(png(400, 300, animated=True))


def test_non_image_and_oversize_rejected():
    with pytest.raises(client.JevValidationError, match="PNG or JPEG"):
        ImageAsset.from_bytes(b"GIF89a....")
    with pytest.raises(client.JevValidationError, match="16 MiB"):
        ImageAsset.from_bytes(b"\xff\xd8\xff" + b"\x00" * (16 * 1024 * 1024))


def test_errors_never_contain_image_bytes():
    data = png(10, 10)
    with pytest.raises(client.JevValidationError) as exc:
        ImageAsset.from_bytes(data)
    assert base64.b64encode(data).decode()[:20] not in str(exc.value)
    assert "data=" not in repr(ImageAsset.from_bytes(png(400, 300)))


# ---- requests with images ----------------------------------------------------------------------

def test_header_and_assets_sent_only_with_images():
    img = ImageAsset.from_bytes(png(400, 300))
    with patch(POST, return_value=_ok()) as post:
        client.call_jev({"img": "ad-image-1"}, Q, provider="typesafe", api_key=KEY, assets={"ad-image-1": img})
    headers = post.call_args.kwargs["headers"]
    assert headers[IMAGES_HEADER[0]] == IMAGES_HEADER[1]
    body = json.loads(post.call_args.kwargs["data"])
    assert body["assets"]["ad-image-1"] == {"type": "image", "format": "png",
                                            "data_base64": base64.b64encode(img.data).decode("ascii")}
    with patch(POST, return_value=_ok()) as post:
        client.call_jev({"text": "plain"}, {"q": {"type": "noul", "instructions": "Text?"}},
                        provider="typesafe", api_key=KEY)
    assert IMAGES_HEADER[0] not in post.call_args.kwargs["headers"]
    assert "assets" not in json.loads(post.call_args.kwargs["data"])


def test_unreferenced_asset_rejected_before_sending():
    img = ImageAsset.from_bytes(png(400, 300))
    with patch(POST) as post, pytest.raises(client.JevValidationError, match="not referenced"):
        client.call_jev({"img": "other"}, Q, provider="typesafe", api_key=KEY, assets={"ad-image-1": img})
    post.assert_not_called()


def test_asset_key_byte_limit():
    img = ImageAsset.from_bytes(png(400, 300))
    long_key = "k" * 1025
    with pytest.raises(client.JevValidationError, match="1024"):
        client.call_jev({"img": long_key}, Q, provider="typesafe", api_key=KEY, assets={long_key: img})


def test_cache_keys_on_image_content_not_bytes(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    red, blue = ImageAsset.from_bytes(png(400, 300)), ImageAsset.from_bytes(png(400, 300, color=(0, 0, 255)))
    state = {"img": "ad-image-1"}
    with patch(POST, return_value=_ok()) as post:
        _, hit1 = client.cached_call(cache, state, Q, provider="typesafe", api_key=KEY, assets={"ad-image-1": red})
        _, hit2 = client.cached_call(cache, state, Q, provider="typesafe", api_key=KEY, assets={"ad-image-1": red})
        _, hit3 = client.cached_call(cache, state, Q, provider="typesafe", api_key=KEY, assets={"ad-image-1": blue})
    assert (hit1, hit2, hit3) == (False, True, False)
    assert post.call_count == 2
    stored = "".join(p.read_text() for p in tmp_path.rglob("*.json"))
    assert base64.b64encode(red.data).decode()[:40] not in stored


def test_image_tokens_scale_with_pixels():
    assert estimate_image_tokens(1_000_000) == 2000
    assert estimate_image_tokens(1200 * 1200) == 2880
    # Live points: a 400x300 image cost ~230 tokens, a 1200x1200 ad image ~2,500; never estimate under.
    assert estimate_image_tokens(400 * 300) >= 230 and estimate_image_tokens(1200 * 1200) >= 2500
    diff = estimate_tokens({"img": "k"}, Q, image_pixels=1_000_000) - estimate_tokens({"img": "k"}, Q)
    assert abs(diff - TOKEN_FIT.per_megapixel) <= 1
