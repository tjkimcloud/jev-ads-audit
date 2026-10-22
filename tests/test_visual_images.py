"""Images end to end: the visual element points at the prepared image, the judge attaches the file."""

import base64
import hashlib
import json
from unittest.mock import patch

from adsaudit.elements.extract import AssetIn, extract_unit
from adsaudit.judge.images import IMAGES_HEADER, image_ref, image_refs
from tests.test_elements_extract import CTX, unit
from tests.test_jev_images import png
from tests.test_judge import (  # noqa: F401 (fixtures, incl. the autouse fake key and no-network guards)
    POST, FakeJev, _add_unit, _fake_key_and_no_backoff, _judge, _no_network, _sha, env, resolved,
)


def _by_name(u):
    return {e.element: e for e in extract_unit(u, CTX)}


def _prepared(sha, kind="image", position=0):
    return AssetIn(kind=kind, position=position, width=1200, height=627, sha256=sha, path=f"media/{sha[:2]}/{sha}.jpg")


SHA = "ab" * 32


def test_visual_element_points_at_the_prepared_image():
    els = _by_name(unit(body="Verified mobile numbers. No credit caps.", assets=(_prepared(SHA),)))
    assert els["visual"].payload == {"image": image_ref(SHA)}
    assert els["visual"].facts == {"is_video": False}
    assert els["whole"].payload["visual"] == image_ref(SHA)


def test_logo_is_never_the_visual_and_unprepared_images_are_skipped():
    els = _by_name(unit(body="Hi there.", assets=(_prepared(SHA, kind="logo"), AssetIn(kind="image", position=1))))
    assert els["visual"].skipped_reason == "no_prepared_image"
    assert "visual" not in els["whole"].payload


def test_video_cover_frame_is_marked_as_video():
    els = _by_name(unit(format="video", body="Watch this.", assets=(_prepared(SHA, kind="video"),)))
    assert els["visual"].facts == {"is_video": True}


def test_image_refs_finds_nested_references_once():
    ref = image_ref(SHA)
    assert image_refs({"hook": {"text": "x"}, "visual": ref, "list": [ref, "img-nothex"]}) == [ref]


def _write_prepared(root, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    path = root / "media" / sha[:2] / f"{sha}.jpg"
    path.parent.mkdir(parents=True)
    path.write_bytes(data)
    return sha


def _set_visual(conn, unit_id, payload):
    conn.execute(
        "UPDATE elements SET payload = ?, payload_sha256 = ?, skipped_reason = NULL, facts = ? "
        "WHERE unit_id = ? AND element = 'visual'",
        (json.dumps(payload), _sha(payload), json.dumps({"is_video": False}), unit_id),
    )


class HeaderFake(FakeJev):
    def __init__(self):
        super().__init__()
        self.headers = []

    def __call__(self, endpoint, headers=None, data=None, timeout=None):
        self.headers.append(dict(headers or {}))
        return super().__call__(endpoint, headers=headers, data=data, timeout=timeout)


def test_judge_attaches_the_prepared_image(env, resolved):
    ws, root, conn, run_id = env
    unit_id = _add_unit(conn, 0)
    data = png(400, 300)
    sha = _write_prepared(root, data)
    _set_visual(conn, unit_id, {"image": image_ref(sha)})
    fake = HeaderFake()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    i = next(n for n, b in enumerate(fake.bodies) if "visual_type" in b["questions"])
    body, headers = fake.bodies[i], fake.headers[i]
    assert body["state"] == {"image": image_ref(sha)}
    assert body["assets"][image_ref(sha)]["data_base64"] == base64.b64encode(data).decode()
    assert headers[IMAGES_HEADER[0]] == IMAGES_HEADER[1]
    assert all(IMAGES_HEADER[0] not in h for n, h in enumerate(fake.headers) if "assets" not in fake.bodies[n])
    assert report.failed == 0
    assert conn.execute("SELECT COUNT(*) FROM judgments WHERE element = 'visual'").fetchone()[0] >= 5


def test_missing_prepared_file_skips_only_that_element(env, resolved):
    ws, root, conn, run_id = env
    unit_id = _add_unit(conn, 0)
    _set_visual(conn, unit_id, {"image": image_ref("cd" * 32)})  # no file on disk
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    assert report.failed == 1
    assert not any("visual_type" in b["questions"] for b in fake.bodies)
    msg = conn.execute("SELECT error FROM failures WHERE stage = 'judge'").fetchone()[0]
    assert "media stage" in msg
    assert conn.execute("SELECT COUNT(*) FROM judgments WHERE element = 'hook'").fetchone()[0] > 0
