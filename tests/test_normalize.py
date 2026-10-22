import hashlib
import json
import shutil
from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.ops.manifest import start_run
from adsaudit.stages.normalize import NormalizeReport, normalize

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    raw = tmp_path / "incoming"
    shutil.copytree(ACME / "raw", raw)
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        yield ws, root, raw, conn


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _expected_totals(raw: Path):
    ads = [json.loads(p.read_text()) for p in sorted(raw.glob("*.json"))]
    variants = sum(len(a["variants"]) for a in ads)
    assets = sum(len(v["assets"]) for a in ads for v in a["variants"])
    advertisers = {(a["platform"], a["advertiser"]["platform_id"]) for a in ads}
    return len(ads), variants, assets, len(advertisers)


def _run(conn, ws, raw, root) -> tuple[str, NormalizeReport]:
    run_id = start_run(conn, ws.name, "competitor", {"stages": ["normalize"]})
    return run_id, normalize(conn, ws, raw, run_id, ws_root=root)


def test_acme_raw_counts(setup):
    ws, root, raw, conn = setup
    n_ads, n_variants, n_assets, n_advertisers = _expected_totals(raw)
    _, report = _run(conn, ws, raw, root)
    assert (report.files, report.read, report.inserted, report.updated, report.invalid, report.skipped_unverified) == (
        n_ads, n_ads, n_ads, 0, 0, 0
    )
    assert _count(conn, "ads") == n_ads
    assert _count(conn, "variants") == n_variants
    assert _count(conn, "assets") == n_assets
    assert _count(conn, "advertisers") == n_advertisers
    assert _count(conn, "failures") == 0 and report.failed == 0
    # Unverified workspace IDs are stored but flagged.
    assert "linkedin:globex-leads-ai" in report.unverified
    assert "meta:100000000000002" in report.unverified
    assert "linkedin:acme-data" not in report.unverified


def test_stored_values(setup):
    ws, root, raw, conn = setup
    run_id, _ = _run(conn, ws, raw, root)
    ad = conn.execute("SELECT * FROM ads WHERE record_id = 'linkedin:700000001'").fetchone()
    assert ad["brand"] == "Acme Data" and ad["is_subject_brand"] == 1
    assert ad["first_observed_run"] == run_id == ad["last_observed_run"]
    assert json.loads(ad["regions"]) == ["US"]
    assert ad["language"] is None
    v = conn.execute("SELECT * FROM variants WHERE variant_id = 'linkedin:700000001#v0'").fetchone()
    assert v["destination_url_raw"].startswith("https://www.acme-data.example/pricing/?utm_source")
    assert v["destination_url_clean"] == "https://www.acme-data.example/pricing"
    assert v["primary_text_cutoff"] == 150
    a = conn.execute("SELECT * FROM assets WHERE asset_id = 'linkedin:700000001#v0/a0'").fetchone()
    assert a["kind"] == "image" and a["width"] == 1200 and a["aspect_ratio"] == pytest.approx(1200 / 627, abs=1e-3)
    assert a["path"] is None and a["sha256"] is None  # media columns wait for downloads
    competitor = conn.execute("SELECT brand, is_subject_brand FROM ads WHERE advertiser_platform_id = 'globex-leads-ai'").fetchone()
    assert tuple(competitor) == ("Globex Leads", 0)
    adv = conn.execute("SELECT * FROM advertisers WHERE platform = 'meta' AND platform_id = '100000000000002'").fetchone()
    assert adv["brand"] == "Globex Leads" and adv["verified"] == 0 and adv["kind"] == "page"


def test_raw_copied_and_hashed(setup):
    ws, root, raw, conn = setup
    run_id, _ = _run(conn, ws, raw, root)
    rows = conn.execute("SELECT record_id, raw_path, raw_sha256 FROM ads").fetchall()
    for r in rows:
        copied = root / r["raw_path"]
        assert copied.parent == root / "raw" / run_id
        assert hashlib.sha256(copied.read_bytes()).hexdigest() == r["raw_sha256"]
        assert copied.read_bytes() == (raw / copied.name).read_bytes()


def test_rerun_is_idempotent_and_updates_sightings(setup):
    ws, root, raw, conn = setup
    run1, _ = _run(conn, ws, raw, root)
    before = {t: _count(conn, t) for t in ("ads", "variants", "assets", "advertisers")}

    path = raw / "linkedin_700000001.json"
    data = json.loads(path.read_text())
    original_first = data["first_seen"]
    data["first_seen"] = "2026-09-30"  # later than before: must not move first_seen forward
    data["last_seen"] = "2026-10-08"
    data["still_active"] = False
    path.write_text(json.dumps(data))

    run2, report = _run(conn, ws, raw, root)
    assert (report.inserted, report.updated) == (0, before["ads"])
    assert {t: _count(conn, t) for t in before} == before
    ad = conn.execute("SELECT * FROM ads WHERE record_id = 'linkedin:700000001'").fetchone()
    assert ad["first_seen"] == original_first
    assert ad["last_seen"] == "2026-10-08"
    assert ad["still_active"] == 0
    assert ad["first_observed_run"] == run1 and ad["last_observed_run"] == run2
    assert ad["raw_path"] == f"raw/{run2}/linkedin_700000001.json"


def test_last_seen_never_moves_backwards(setup):
    ws, root, raw, conn = setup
    _run(conn, ws, raw, root)
    path = raw / "linkedin_700000001.json"
    data = json.loads(path.read_text())
    data["last_seen"] = "2025-01-01"
    path.write_text(json.dumps(data))
    _run(conn, ws, raw, root)
    assert conn.execute("SELECT last_seen FROM ads WHERE record_id='linkedin:700000001'").fetchone()[0] == "2026-10-01"


def test_media_columns_survive_a_rerun(setup):
    ws, root, raw, conn = setup
    _run(conn, ws, raw, root)
    conn.execute("UPDATE assets SET path = 'media/x.jpg', sha256 = 'abc' WHERE asset_id = 'linkedin:700000001#v0/a0'")
    _run(conn, ws, raw, root)
    row = conn.execute("SELECT path, sha256 FROM assets WHERE asset_id = 'linkedin:700000001#v0/a0'").fetchone()
    assert tuple(row) == ("media/x.jpg", "abc")


def test_measured_dimensions_survive_a_rerun_without_raw_dimensions(setup):
    # The media stage measures width/height from the pixels; an observation that doesn't report
    # dimensions for the same source_url must not wipe them (while path etc. are kept).
    ws, root, raw, conn = setup
    path = raw / "linkedin_700000001.json"
    data = json.loads(path.read_text())
    for key in ("width", "height"):
        data["variants"][0]["assets"][0].pop(key, None)
    path.write_text(json.dumps(data))
    _run(conn, ws, raw, root)
    asset = "linkedin:700000001#v0/a0"
    conn.execute("UPDATE assets SET path = 'media/x.jpg', width = 1200, height = 600, aspect_ratio = 2.0 "
                 "WHERE asset_id = ?", (asset,))
    _run(conn, ws, raw, root)
    row = conn.execute("SELECT path, width, height, aspect_ratio FROM assets WHERE asset_id = ?", (asset,)).fetchone()
    assert tuple(row) == ("media/x.jpg", 1200, 600, 2.0)

    data["variants"][0]["assets"][0]["source_url"] = "https://example.invalid/acme-demo/other.jpg"
    path.write_text(json.dumps(data))
    _run(conn, ws, raw, root)
    row = conn.execute("SELECT path, width, height, aspect_ratio FROM assets WHERE asset_id = ?", (asset,)).fetchone()
    assert tuple(row) == (None, None, None, None)  # a new image: the old measurements don't apply


def test_invalid_file_records_failure_and_others_are_stored(setup):
    ws, root, raw, conn = setup
    bad = json.loads((raw / "linkedin_700000001.json").read_text())
    bad["library_id"] = "999"
    bad["variants"][0]["body"] = "SECRET-AD-COPY\x00"
    bad["surprise"] = "SECRET-EXTRA"
    (raw / "zz_bad.json").write_text(json.dumps(bad))
    (raw / "zz_broken.json").write_text("{not json")
    n_ads = len(list((ACME / "raw").glob("*.json")))

    run_id, report = _run(conn, ws, raw, root)
    assert report.invalid == 2
    assert report.inserted == n_ads
    rows = conn.execute("SELECT * FROM failures WHERE run_id = ? ORDER BY record", (run_id,)).fetchall()
    assert [(r["stage"], r["record"], r["outcome"]) for r in rows] == [
        ("normalize", "zz_bad.json", "skipped"), ("normalize", "zz_broken.json", "skipped"),
    ]
    assert "variants.0.body" in rows[0]["error"]
    assert "surprise" in rows[0]["error"]  # the location (a key) is named...
    assert "SECRET" not in rows[0]["error"]  # ...values never are
    assert conn.execute("SELECT COUNT(*) FROM ads WHERE record_id = 'linkedin:999'").fetchone()[0] == 0


def test_list_file_is_accepted(setup):
    ws, root, raw, conn = setup
    a = json.loads((raw / "linkedin_700000001.json").read_text())
    b = json.loads((raw / "linkedin_700000002.json").read_text())
    for p in raw.glob("*.json"):
        p.unlink()
    (raw / "batch.json").write_text(json.dumps([a, b]))
    _, report = _run(conn, ws, raw, root)
    assert (report.files, report.read, report.inserted) == (1, 2, 2)


def test_unknown_advertiser_is_skipped_and_logged(setup):
    ws, root, raw, conn = setup
    stray = json.loads((raw / "linkedin_700000001.json").read_text())
    stray["library_id"] = "555"
    stray["advertiser"] = {"name": "Initech Intel", "platform_id": "initech-intel-unlisted", "kind": "page"}
    (raw / "zz_stray.json").write_text(json.dumps(stray))
    run_id, report = _run(conn, ws, raw, root)
    assert report.skipped_unverified == 1
    assert conn.execute("SELECT COUNT(*) FROM ads WHERE record_id = 'linkedin:555'").fetchone()[0] == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM advertisers WHERE platform_id = 'initech-intel-unlisted'"
    ).fetchone()[0] == 0
    f = conn.execute("SELECT record, outcome, error FROM failures WHERE run_id = ?", (run_id,)).fetchone()
    assert f["record"] == "linkedin:555" and f["outcome"] == "skipped"
    assert "not in the workspace" in f["error"]


def test_id_on_another_channel_does_not_resolve(setup):
    ws, root, raw, conn = setup
    for p in raw.glob("*.json"):
        p.unlink()
    ad = json.loads((ACME / "raw" / "meta_800000000000001.json").read_text())
    ad["advertiser"]["platform_id"] = "acme-data"  # a LinkedIn ID used on Meta
    (raw / "x.json").write_text(json.dumps(ad))
    _, report = _run(conn, ws, raw, root)
    assert report.skipped_unverified == 1 and report.inserted == 0


def test_missing_raw_dir_is_a_user_error(setup, tmp_path):
    from adsaudit.errors import UserError

    ws, root, _, conn = setup
    run_id = start_run(conn, ws.name, "competitor", {})
    with pytest.raises(UserError):
        normalize(conn, ws, tmp_path / "nope", run_id, ws_root=root)


def _edit_raw(raw: Path, name: str, change) -> None:
    path = raw / name
    data = json.loads(path.read_text())
    change(data)
    path.write_text(json.dumps(data))


def test_variants_and_assets_carry_last_observed_run(setup):
    ws, root, raw, conn = setup
    _run(conn, ws, raw, root)
    _edit_raw(raw, "meta_800000000000004.json", lambda d: d.update(variants=d["variants"][:1]))  # 3 -> 1 version
    run2, _ = _run(conn, ws, raw, root)
    current = conn.execute(
        "SELECT variant_id FROM current_variants WHERE record_id = 'meta:800000000000004'"
    ).fetchall()
    assert [r[0] for r in current] == ["meta:800000000000004#v0"]
    assert conn.execute(
        "SELECT COUNT(*) FROM variants WHERE record_id = 'meta:800000000000004'"
    ).fetchone()[0] == 3  # never deleted
    stale = conn.execute(
        "SELECT COUNT(*) FROM assets WHERE record_id = 'meta:800000000000004' AND last_observed_run != ?", (run2,)
    ).fetchone()[0]
    assert stale == 2
    assert conn.execute("SELECT COUNT(*) FROM variants WHERE last_observed_run IS NULL").fetchone()[0] == 0


def test_none_never_wipes_and_older_observations_dont_overwrite(setup):
    ws, root, raw, conn = setup
    run1, _ = _run(conn, ws, raw, root)
    _edit_raw(raw, "linkedin_700000001.json", lambda d: d.update(still_active=None, sub_platform=None))
    _run(conn, ws, raw, root)
    ad = conn.execute("SELECT still_active, sub_platform FROM ads WHERE record_id='linkedin:700000001'").fetchone()
    assert tuple(ad) == (1, "feed")

    def older(d):
        d["provenance"]["collected_at"] = "2026-09-01T00:00:00Z"
        d["variants"][0]["body"] = "Old copy from an earlier snapshot"
        d["first_seen"] = "2025-01-01"
        d["still_active"] = False

    _edit_raw(raw, "linkedin_700000001.json", older)
    before = conn.execute("SELECT last_observed_run FROM ads WHERE record_id='linkedin:700000001'").fetchone()[0]
    _, report = _run(conn, ws, raw, root)
    ad = conn.execute("SELECT * FROM ads WHERE record_id='linkedin:700000001'").fetchone()
    assert ad["first_seen"] == "2025-01-01"  # dates still merge
    assert ad["still_active"] == 1 and ad["last_observed_run"] == before
    body = conn.execute("SELECT body FROM variants WHERE variant_id='linkedin:700000001#v0'").fetchone()[0]
    assert body.startswith("Your reps waste hours")
    assert report.stale == 1 and report.updated == report.read - 1


def test_changed_source_url_resets_media_columns(setup):
    ws, root, raw, conn = setup
    _run(conn, ws, raw, root)
    aid = "linkedin:700000001#v0/a0"
    conn.execute(
        "UPDATE assets SET path='media/x.jpg', thumb_path='t', sha256='s', phash='p', vision_desc='{}', "
        "vision_model='m', vision_version='1', code_features='{}' WHERE asset_id = ?", (aid,)
    )

    def new_image(d):
        d["variants"][0]["assets"][0]["source_url"] = "https://example.invalid/acme-demo/new.jpg"
        d["variants"][0]["assets"][0]["ocr_text"] = None

    _edit_raw(raw, "linkedin_700000001.json", new_image)
    _run(conn, ws, raw, root)
    row = conn.execute("SELECT * FROM assets WHERE asset_id = ?", (aid,)).fetchone()
    for col in ("path", "thumb_path", "sha256", "phash", "vision_desc", "vision_model", "vision_version",
                "code_features", "ocr_text"):
        assert row[col] is None, col
    assert row["source_url"].endswith("/new.jpg")


def test_carousel_card_fields_stored(setup):
    ws, root, raw, conn = setup
    _run(conn, ws, raw, root)
    cards = conn.execute(
        "SELECT card_headline, card_destination_url FROM assets WHERE kind = 'carousel_card' ORDER BY asset_id"
    ).fetchall()
    assert cards and all(c["card_headline"] for c in cards)
    assert any(c["card_destination_url"] for c in cards)


def test_symlinks_and_outside_files_are_skipped(setup, tmp_path):
    ws, root, raw, conn = setup
    outside = tmp_path / "outside.json"
    shutil.copy(raw / "linkedin_700000001.json", outside)
    (raw / "zz_link.json").symlink_to(outside)
    (raw / "zz_dir.json").mkdir()
    run_id, report = _run(conn, ws, raw, root)
    assert report.failed == 2
    records = {r[0] for r in conn.execute("SELECT record FROM failures WHERE run_id = ?", (run_id,))}
    assert records == {"zz_link.json", "zz_dir.json"}


def test_oversized_file_is_skipped(setup, monkeypatch):
    from adsaudit.stages import normalize as mod

    ws, root, raw, conn = setup
    monkeypatch.setattr(mod, "MAX_RAW_BYTES", 500)
    run_id, report = _run(conn, ws, raw, root)
    assert report.failed == report.files and report.inserted == 0
    errors = {r[0] for r in conn.execute("SELECT error FROM failures WHERE run_id = ?", (run_id,))}
    assert all("larger than" in e for e in errors)


def test_duplicate_keys_are_invalid(setup):
    ws, root, raw, conn = setup
    text = (raw / "linkedin_700000001.json").read_text()
    (raw / "zz_dup.json").write_text(text.replace('"format": "image",', '"format": "image",\n  "format": "video",', 1))
    run_id, report = _run(conn, ws, raw, root)
    assert report.invalid == 1
    err = conn.execute("SELECT error FROM failures WHERE record = 'zz_dup.json'").fetchone()[0]
    assert "duplicate JSON key 'format'" in err


def test_archive_conflict_counts_as_failed(setup):
    ws, root, raw, conn = setup
    run_id = start_run(conn, ws.name, "competitor", {})
    archive = root / "raw" / run_id
    archive.mkdir(parents=True)
    (archive / "linkedin_700000001.json").write_text("different bytes")
    report = normalize(conn, ws, raw, run_id, ws_root=root)
    assert report.failed == 1 and report.inserted == report.read - 1


MULTI = "meta_800000000000004.json"  # the 3-version Meta ad


def _observation(raw: Path, collected_at: str, n_variants: int) -> dict:
    data = json.loads((ACME / "raw" / MULTI).read_text())
    data["provenance"]["collected_at"] = collected_at
    data["variants"] = data["variants"][:n_variants]
    return data


def _current(conn, record_id="meta:800000000000004"):
    variants = [r[0] for r in conn.execute(
        "SELECT variant_id FROM current_variants WHERE record_id = ? ORDER BY variant_id", (record_id,))]
    assets = [r[0] for r in conn.execute(
        "SELECT asset_id FROM current_assets WHERE record_id = ? ORDER BY asset_id", (record_id,))]
    return variants, assets


@pytest.mark.parametrize("old_name,new_name", [("a_old.json", "b_new.json"), ("b_old.json", "a_new.json")])
def test_same_run_two_files_only_newest_observation_is_current(setup, old_name, new_name):
    ws, root, raw, conn = setup
    for p in raw.glob("*.json"):
        p.unlink()
    (raw / old_name).write_text(json.dumps(_observation(raw, "2026-09-01T00:00:00Z", 3)))
    (raw / new_name).write_text(json.dumps(_observation(raw, "2026-10-02T00:00:00Z", 1)))
    _, report = _run(conn, ws, raw, root)
    assert _current(conn) == (["meta:800000000000004#v0"], ["meta:800000000000004#v0/a0"])
    # Old file first: its extra versions stay as history. New file first: the old one is stale.
    assert _count(conn, "variants") == (3 if old_name < new_name else 1)
    assert report.inserted == 1 and report.updated + report.stale == 1


@pytest.mark.parametrize("order", ["old_first", "new_first"])
def test_same_file_duplicate_only_newest_observation_is_current(setup, order):
    ws, root, raw, conn = setup
    for p in raw.glob("*.json"):
        p.unlink()
    old = _observation(raw, "2026-09-01T00:00:00Z", 3)
    new = _observation(raw, "2026-10-02T00:00:00Z", 1)
    (raw / "batch.json").write_text(json.dumps([old, new] if order == "old_first" else [new, old]))
    _, report = _run(conn, ws, raw, root)
    assert _current(conn) == (["meta:800000000000004#v0"], ["meta:800000000000004#v0/a0"])
    assert (report.inserted, report.updated, report.stale) == ((1, 1, 0) if order == "old_first" else (1, 0, 1))
