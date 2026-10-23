"""The media stage end to end on the synthetic Acme ads, with the HTTP layer faked."""

from __future__ import annotations

import hashlib
import io
import shutil
from pathlib import Path

import pytest
from PIL import Image

from adsaudit import cli
from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.imaging.download import Downloader
from adsaudit.ops.manifest import start_run
from adsaudit.stages import media as media_stage
from adsaudit.stages.media import MediaReport, fetch_media, prepared_image_path
from adsaudit.stages.normalize import normalize
from adsaudit.stages.runner import STAGES, parse_stages
from tests.media_fakes import FakeClock, FakeResolver, FakeResponse, image_bytes
from tests.test_media_prepare import assert_within_jev_limits

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"
IMAGE_KINDS = ("image", "carousel_card", "document_page", "logo")


class ImageServer:
    """Serves a distinct generated image for every path ending in .jpg/.png; 404 otherwise.
    Paths listed in `broken` get the given response instead."""

    def __init__(self):
        self.requests = []
        self.broken: dict[str, FakeResponse] = {}

    def __call__(self, req):
        self.requests.append(req)
        path = req.target.split("?", 1)[0]
        if req.target in self.broken:
            return self.broken[req.target]
        if path.endswith((".jpg", ".png")):
            color = tuple(hashlib.sha256(path.encode()).digest()[:3])
            return FakeResponse(200, {"content-type": "image/jpeg"},
                                [image_bytes(size=(1200, 628), fmt="JPEG", color=color)])
        return FakeResponse(404, {"content-type": "text/html"}, [b"nope"])


def make_downloader(server):
    clock = FakeClock()
    return Downloader(resolver=FakeResolver(), transport=server, clock=clock, sleep=clock.sleep)


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {"stages": ["normalize", "media"]})
        normalize(conn, ws, ACME / "raw", run_id, ws_root=root)
        yield ws, root, conn, run_id


def _eligible(conn):
    return conn.execute(
        f"SELECT * FROM current_assets WHERE kind IN ({','.join('?' * len(IMAGE_KINDS))}) ORDER BY asset_id",
        IMAGE_KINDS,
    ).fetchall()


def test_media_stage_order():
    assert STAGES == ("collect", "normalize", "media", "pages", "elements", "concepts", "judge")
    assert parse_stages("judge,media,normalize") == ("normalize", "media", "judge")


def test_prepares_every_current_image_asset(setup):
    ws, root, conn, run_id = setup
    server = ImageServer()
    report = fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(server))
    rows = _eligible(conn)
    urls = {r["source_url"] for r in rows}
    assert report == MediaReport(downloaded=len(urls), prepared=len(rows), unchanged=0, failed=0, skipped_no_url=0)
    assert len(server.requests) == len(urls)  # one fetch per distinct URL
    for r in rows:
        path, thumb = root / r["path"], root / r["thumb_path"]
        assert not Path(r["path"]).is_absolute()
        assert r["path"] == f"media/{r['sha256'][:2]}/{r['sha256']}.jpg"
        assert r["thumb_path"] == f"media/thumbs/{r['sha256']}.jpg"
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == r["sha256"]
        assert_within_jev_limits(data)
        with Image.open(thumb) as th:
            assert max(th.size) <= 400
        assert (r["width"], r["height"], r["aspect_ratio"]) == (1200, 628, round(1200 / 628, 4))
        assert len(r["phash"]) == 16
    # videos without an image-looking URL are left alone
    videos = conn.execute("SELECT path FROM current_assets WHERE kind = 'video'").fetchall()
    assert videos and all(v["path"] is None for v in videos)


def test_rerun_is_idempotent_and_offline(setup):
    ws, root, conn, run_id = setup
    fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(ImageServer()))
    before = [dict(r) for r in _eligible(conn)]
    server = ImageServer()
    report = fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(server))
    assert server.requests == []
    assert report == MediaReport(unchanged=len(before))
    assert [dict(r) for r in _eligible(conn)] == before


def test_missing_file_is_redownloaded_and_same_hash_counts_unchanged(setup):
    ws, root, conn, run_id = setup
    fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(ImageServer()))
    row = _eligible(conn)[0]
    (root / row["path"]).unlink()
    server = ImageServer()
    report = fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(server))
    assert report.downloaded == 1 and report.prepared == 0 and report.failed == 0
    assert report.unchanged == len(_eligible(conn))
    assert (root / row["path"]).is_file()


def test_reuses_a_prepared_file_for_another_asset_with_the_same_url(setup):
    ws, root, conn, run_id = setup
    fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(ImageServer()))
    first, second = _eligible(conn)[:2]
    conn.execute(
        "UPDATE assets SET source_url = ?, path = NULL, thumb_path = NULL, sha256 = NULL, phash = NULL "
        "WHERE asset_id = ?", (first["source_url"], second["asset_id"]),
    )
    server = ImageServer()
    report = fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(server))
    assert server.requests == [] and report.prepared == 1 and report.downloaded == 0
    again = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (second["asset_id"],)).fetchone()
    assert (again["path"], again["sha256"]) == (first["path"], first["sha256"])


def test_video_with_image_url_is_treated_as_poster(setup):
    ws, root, conn, run_id = setup
    video = conn.execute("SELECT asset_id FROM current_assets WHERE kind = 'video' LIMIT 1").fetchone()
    conn.execute("UPDATE assets SET source_url = ? WHERE asset_id = ?",
                 ("https://example.invalid/acme-demo/poster.jpg?w=1", video["asset_id"]))
    fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(ImageServer()))
    assert conn.execute("SELECT path FROM assets WHERE asset_id = ?", (video["asset_id"],)).fetchone()["path"]


def test_no_url_and_failures_are_counted_and_logged_without_query_strings(setup):
    ws, root, conn, run_id = setup
    rows = _eligible(conn)
    conn.execute("UPDATE assets SET source_url = NULL WHERE asset_id = ?", (rows[0]["asset_id"],))
    conn.execute("UPDATE assets SET source_url = ? WHERE asset_id = ?",
                 ("https://example.invalid/acme-demo/gone.jpg?sig=s3cr3t&exp=1", rows[1]["asset_id"]))
    conn.execute("UPDATE assets SET source_url = ? WHERE asset_id = ?",
                 ("https://example.invalid/acme-demo/fake.jpg", rows[2]["asset_id"]))
    conn.execute("UPDATE assets SET source_url = ? WHERE asset_id = ?",
                 ("https://example.invalid/acme-demo/busy.jpg", rows[3]["asset_id"]))
    server = ImageServer()
    server.broken["/acme-demo/gone.jpg?sig=s3cr3t&exp=1"] = FakeResponse(404, {}, [b""])
    server.broken["/acme-demo/fake.jpg"] = FakeResponse(200, {"content-type": "image/jpeg"}, [b"\xff\xd8\xff" + b"junk"])
    server.broken["/acme-demo/busy.jpg"] = FakeResponse(503, {}, [b""])
    report = fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(server))
    assert report.skipped_no_url == 1 and report.failed == 3

    failures = {f["record"]: dict(f) for f in conn.execute("SELECT * FROM failures WHERE stage = 'media'")}
    assert set(failures) == {rows[1]["asset_id"], rows[2]["asset_id"], rows[3]["asset_id"]}
    assert failures[rows[1]["asset_id"]]["outcome"] == "marked_missing"
    assert failures[rows[2]["asset_id"]]["outcome"] == "marked_missing"
    assert failures[rows[3]["asset_id"]]["outcome"] == "skipped"
    for f in failures.values():
        assert "example.invalid" in f["error"]
        assert "s3cr3t" not in f["error"] and "?" not in f["error"] and "/acme-demo" not in f["error"]
    for r in rows[:4]:
        assert conn.execute("SELECT path FROM assets WHERE asset_id = ?", (r["asset_id"],)).fetchone()["path"] is None
    # nothing half-written for the undecodable one
    assert not list((root / "media").glob("**/.tmp-*"))


def test_limit_caps_downloads(setup):
    ws, root, conn, run_id = setup
    server = ImageServer()
    report = fetch_media(conn, ws, run_id, ws_root=root, limit=3, downloader=make_downloader(server))
    assert report.downloaded == 3 and len(server.requests) == 3


def test_prepared_image_path_for_a_unit(setup):
    ws, root, conn, run_id = setup
    fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(ImageServer()))
    carousel = conn.execute(
        "SELECT variant_id FROM current_assets WHERE kind = 'carousel_card' ORDER BY variant_id LIMIT 1"
    ).fetchone()["variant_id"]
    first = conn.execute(
        "SELECT path FROM current_assets WHERE variant_id = ? AND path IS NOT NULL ORDER BY position, asset_id",
        (carousel,),
    ).fetchone()["path"]
    assert prepared_image_path(conn, root, carousel) == root / first
    assert prepared_image_path(conn, root, "linkedin:nope#v0") is None


def test_cli_media_command(setup, monkeypatch, tmp_path):
    ws, root, conn, run_id = setup
    server = ImageServer()
    monkeypatch.setattr(media_stage, "default_downloader", lambda: make_downloader(server))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert cli.main(["-w", str(root), "media", "--limit", "2"]) == 0
    text = out.getvalue()
    assert "media: downloaded 2, prepared 2, unchanged 0, failed 0, skipped_no_url 0" in text
    run = conn.execute("SELECT * FROM runs ORDER BY started_at DESC, run_id DESC LIMIT 1").fetchone()
    assert run["status"] == "succeeded" and '"media"' in run["manifest"]


def test_cli_run_with_media_stage(setup, monkeypatch, tmp_path):
    ws, root, conn, run_id = setup
    server = ImageServer()
    monkeypatch.setattr(media_stage, "default_downloader", lambda: make_downloader(server))
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    assert cli.main(["-w", str(root), "run", "--stages", "media"]) == 0
    assert "media: downloaded" in out.getvalue()


def test_a_failed_url_is_fetched_once_per_call(setup):
    ws, root, conn, run_id = setup
    rows = _eligible(conn)
    bad = "https://example.invalid/acme-demo/missing.jpg"
    for r in rows[:2]:
        conn.execute("UPDATE assets SET source_url = ? WHERE asset_id = ?", (bad, r["asset_id"]))
    server = ImageServer()
    server.broken["/acme-demo/missing.jpg"] = FakeResponse(404, {}, [b""])
    report = fetch_media(conn, ws, run_id, ws_root=root, downloader=make_downloader(server))
    assert report.failed == 2
    assert [r.target for r in server.requests].count("/acme-demo/missing.jpg") == 1
    assert conn.execute("SELECT COUNT(*) FROM failures WHERE stage = 'media'").fetchone()[0] == 2
