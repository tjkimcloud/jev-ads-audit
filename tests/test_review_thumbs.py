"""Review page thumbnails: GET /api/thumb/<sha256>, the unit's thumbnail in the ad and card JSON,
and the page's blob-URL image display under a CSP that adds only blob:."""

from __future__ import annotations

import json
import threading
from importlib import resources

import pytest

from adsaudit.db.connection import database
from adsaudit.review.server import CSP_BASE, make_server
from tests.media_fakes import image_bytes
from tests.review_data import COLLECTED, RUN, add_ad, add_element, add_judgment, add_run, choice_answer, noul_answer
from tests.test_review_server import _request, _ws

IMG = "a" * 64      # the ad's image (position 1)
LOGO = "b" * 64     # a logo at position 0: never the unit's thumbnail
NOFILE = "c" * 64   # an asset row whose thumbnail file is missing
ORPHAN = "d" * 64   # a thumbnail file with no asset row
LINKED = "e" * 64   # an asset whose thumbnail is a symlink out of media/thumbs
THUMB = image_bytes((120, 80), fmt="JPEG")


def _asset(conn, variant, n, kind, sha, *, thumb=True):
    record_id = variant.split("#")[0]
    conn.execute(
        "INSERT INTO assets (asset_id, record_id, variant_id, kind, position, path, thumb_path, sha256, "
        "last_observed_run, last_collected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (f"{variant}/a{n}", record_id, variant, kind, n, f"media/{sha[:2]}/{sha}.jpg",
         f"media/thumbs/{sha}.jpg" if thumb else None, sha, RUN, COLLECTED),
    )


@pytest.fixture
def ws_root(tmp_path):
    thumbs = tmp_path / "media" / "thumbs"
    thumbs.mkdir(parents=True)
    for sha in (IMG, LOGO, ORPHAN):
        (thumbs / f"{sha}.jpg").write_bytes(THUMB)
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"not for the page")
    (thumbs / f"{LINKED}.jpg").symlink_to(outside)
    with database(tmp_path / "audit.db") as conn:
        add_run(conn)
        v = add_ad(conn, "linkedin:1")
        _asset(conn, v, 0, "logo", LOGO)
        _asset(conn, v, 1, "image", IMG)
        _asset(conn, v, 2, "image", NOFILE)
        _asset(conn, v, 3, "image", LINKED)
        sv = add_element(conn, v, "visual", {"image": f"img-{IMG}", "format": "image"})
        add_judgment(conn, v, "visual", "visual_style", choice_answer("photo", {"photo": 0.7, "illustration": 0.3}), state_sha256=sv)
        sh = add_element(conn, v, "hook", {"text": "A fictional hook"})
        add_judgment(conn, v, "hook", "names_pain", noul_answer(0.8), state_sha256=sh)
        g = add_ad(conn, "linkedin:2", brand="Globex Leads")
        _asset(conn, g, 0, "logo", LOGO)  # only a logo: no unit thumbnail
        sg = add_element(conn, g, "hook", {"text": "Globex hook"})
        add_judgment(conn, g, "hook", "names_pain", noul_answer(0.6), state_sha256=sg)
    return tmp_path


def _serve(ws_root, mode):
    server = make_server(ws_root, _ws(), reviewer="Pat Example", seed=1, mode=mode)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return server, thread


@pytest.fixture(params=["ads"])
def srv(ws_root, request):
    server, thread = _serve(ws_root, request.param)
    yield server
    server.shutdown()
    server.server_close()
    thread.join(5)


@pytest.fixture
def cards(ws_root):
    server, thread = _serve(ws_root, "cards")
    yield server
    server.shutdown()
    server.server_close()
    thread.join(5)


def _json(server, path):
    status, _, body = _request(server, "GET", path)
    assert status == 200, body
    return json.loads(body)


# -- the route ---------------------------------------------------------------------------------


def test_serves_a_known_thumbnail_with_image_headers(srv):
    status, headers, body = _request(srv, "GET", f"/api/thumb/{IMG}")
    assert status == 200
    assert body == THUMB
    assert headers["Content-Type"] == "image/jpeg"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "private, max-age=300"
    assert headers["Content-Length"] == str(len(THUMB))


@pytest.mark.parametrize("token", [False, "wrong-token"])
def test_thumb_needs_the_token(srv, token):
    status, _, body = _request(srv, "GET", f"/api/thumb/{IMG}", token=token)
    assert status == 403 and THUMB not in body


@pytest.mark.parametrize("host", ["evil.example", "localhost:1", "127.0.0.1"])
def test_thumb_needs_the_host(srv, host):
    status, _, body = _request(srv, "GET", f"/api/thumb/{IMG}", host=host)
    assert status == 403 and THUMB not in body


@pytest.mark.parametrize("sha", [ORPHAN, NOFILE, LINKED, "f" * 64])
def test_unknown_missing_or_escaping_thumbnails_are_404(srv, sha):
    status, headers, body = _request(srv, "GET", f"/api/thumb/{sha}")
    assert status == 404
    assert headers["Content-Type"] == "application/json"
    assert b"not for the page" not in body


@pytest.mark.parametrize("tail", [
    "A" * 64,                       # upper-case hex
    "a" * 63, "a" * 65,             # wrong length
    "g" * 64,                       # not hex
    f"{IMG}.jpg",
    f"../thumbs/{IMG}",
    f"..%2F..%2Fsecret.jpg",
    f"%2e%2e/{IMG}",
    f"{IMG}/",
    "",
])
def test_non_hex_or_traversal_paths_are_404(srv, tail):
    status, _, body = _request(srv, "GET", f"/api/thumb/{tail}")
    assert status == 404
    assert THUMB not in body and b"not for the page" not in body


def test_thumb_is_get_only(srv):
    status, _, _ = _request(srv, "POST", f"/api/thumb/{IMG}", body={})
    assert status in (404, 405)


# -- the JSON ----------------------------------------------------------------------------------


def test_ad_json_names_the_first_non_logo_thumbnail(srv):
    session = _json(srv, "/api/session")
    by_unit = {a["unit_id"]: i for i, a in enumerate(session["queue"])}
    ad = _json(srv, f"/api/ad/{by_unit['linkedin:1#v0']}")
    assert ad["thumb"] == IMG
    globex = _json(srv, f"/api/ad/{by_unit['linkedin:2#v0']}")
    assert globex["thumb"] is None


def test_card_json_names_the_unit_thumbnail(cards):
    session = _json(cards, "/api/session")
    items = [_json(cards, f"/api/judgment/{j}") for j in session["queue"]]
    thumbs = {i["unit_id"]: i["thumb"] for i in items}
    assert thumbs == {"linkedin:1#v0": IMG, "linkedin:2#v0": None}


# -- the page ----------------------------------------------------------------------------------


def _html() -> str:
    return resources.files("adsaudit.review").joinpath("static/index.html").read_text(encoding="utf-8")


def test_csp_adds_blob_images_and_nothing_broader(srv):
    assert CSP_BASE == "default-src 'self'; img-src 'self' data: blob:"
    _, headers, _ = _request(srv, "GET", "/", token=False)
    csp = headers["Content-Security-Policy"]
    directives = {d.split()[0]: d.split()[1:] for d in (x.strip() for x in csp.split(";")) if d}
    assert directives["img-src"] == ["'self'", "data:", "blob:"]
    assert directives["default-src"] == ["'self'"]
    for name, sources in directives.items():
        if name != "img-src":
            assert "blob:" not in sources and "data:" not in sources, name
    assert "*" not in csp and "http" not in csp and "unsafe" not in csp


def test_page_loads_thumbnails_as_blobs_with_the_token_and_revokes_them():
    html = _html()
    assert "'/api/thumb/' + " in html
    assert "URL.createObjectURL(" in html and "URL.revokeObjectURL(" in html
    assert "resp.blob()" in html
    assert "alt = 'Ad image'" in html
    assert "innerHTML" not in html
    assert "/^img-([0-9a-f]{64})$/" in html
