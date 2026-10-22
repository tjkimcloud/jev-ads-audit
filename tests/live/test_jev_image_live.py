"""Live check that Jev reads an attached image. Skipped unless ADSAUDIT_LIVE=1 and a Jev key is set."""

import os
from pathlib import Path

import pytest

from adsaudit.judge import client
from adsaudit.judge.images import ImageAsset

pytestmark = pytest.mark.skipif(os.environ.get("ADSAUDIT_LIVE") != "1", reason="live test: set ADSAUDIT_LIVE=1")


def _half_red_png(width=400, height=300):
    import struct
    import zlib

    def chunk(ctype, payload):
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", zlib.crc32(ctype + payload))

    row = b"\x00" + bytes((255, 0, 0)) * (width // 2) + bytes((255, 255, 255)) * (width - width // 2)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * height)) + chunk(b"IEND", b""))


def test_jev_reads_an_image():
    if not os.environ.get("TYPESAFE_API_KEY"):
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).resolve().parents[2] / ".env")
    if not os.environ.get("TYPESAFE_API_KEY"):
        pytest.skip("no TYPESAFE_API_KEY")
    img = ImageAsset.from_bytes(_half_red_png())
    questions = {
        "left_red": {"type": "noul", "instructions": "Is the left half of `img` red?"},
        "right_red": {"type": "noul", "instructions": "Is the right half of `img` red?"},
    }
    r = client.call_jev({"img": "test-image"}, questions, provider="typesafe", assets={"test-image": img})
    print(f"\nlive image: left_red={r.answers['left_red']['noul']} right_red={r.answers['right_red']['noul']} "
          f"tokens={r.input_tokens} latency={r.latency_ms}ms")
    assert r.answers["left_red"]["noul"] > 0.5
    assert r.answers["right_red"]["noul"] < 0.5
