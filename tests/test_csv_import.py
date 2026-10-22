import csv
import io
import json
import shutil
from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.ops.manifest import start_run
from adsaudit.records import load_raw_ads
from adsaudit.sources.csv_import import REQUIRED_COLUMNS, csv_to_raw
from adsaudit.stages.normalize import normalize

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


def _row(**over):
    row = {c: "" for c in REQUIRED_COLUMNS}
    row.update(
        library_id="700100001", advertiser_platform_id="globex-leads", advertiser_name="Globex Leads",
        format="image", library_url="https://example.invalid/library/linkedin/700100001",
        first_seen="2026-07-01", last_seen="2026-09-01", still_active="false",
        body="How many deals did you lose to slow follow-up?", headline="Call them first", cta_text="Learn more",
        destination_url="https://globex-leads.example/intent?utm_source=linkedin",
        image_url="https://example.invalid/acme-demo/csv-1.jpg", regions="US; UK",
    )
    row.update(over)
    return row


def _write(path: Path, rows, columns=REQUIRED_COLUMNS, bom=False, newline="\r\n"):
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=list(columns), lineterminator=newline, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + buf.getvalue().encode("utf-8"))
    return path


def _ads(out: Path):
    return {ad.library_id: ad for p in sorted(out.glob("*.json")) for ad in load_raw_ads(p)}


def test_rows_with_the_same_library_id_become_variants(tmp_path):
    rows = [
        _row(),
        _row(library_id="700100002", body="Second ad", image_url=""),
        _row(body="Variant two copy", headline="Second headline", image_url="https://example.invalid/acme-demo/b.jpg"),
    ]
    n = csv_to_raw(_write(tmp_path / "ads.csv", rows), "linkedin", tmp_path / "out")
    assert n == 2
    ads = _ads(tmp_path / "out")
    first = ads["700100001"]
    assert [v.body for v in first.variants] == ["How many deals did you lose to slow follow-up?", "Variant two copy"]
    assert first.variants[1].assets[0].source_url == "https://example.invalid/acme-demo/b.jpg"
    assert first.platform == "linkedin" and first.provenance.source == "csv"
    assert first.regions == ["US", "UK"]
    assert first.still_active is False
    assert first.advertiser.platform_id == "globex-leads"
    assert ads["700100002"].variants[0].assets == []


def test_bom_and_crlf_handled(tmp_path):
    rows = [_row(body="Line one\r\nLine two")]
    csv_to_raw(_write(tmp_path / "bom.csv", rows, bom=True), "linkedin", tmp_path / "out")
    ad = _ads(tmp_path / "out")["700100001"]
    assert ad.library_id == "700100001"  # header's first column read despite the BOM
    assert ad.variants[0].body == "Line one\nLine two"


def test_missing_columns_listed(tmp_path):
    cols = [c for c in REQUIRED_COLUMNS if c not in ("regions", "image_url")]
    path = _write(tmp_path / "short.csv", [_row()], columns=cols)
    with pytest.raises(UserError) as e:
        csv_to_raw(path, "linkedin", tmp_path / "out")
    assert "image_url" in str(e.value) and "regions" in str(e.value)
    assert not (tmp_path / "out").exists()


def test_extra_columns_ignored_and_order_free(tmp_path):
    cols = ["notes", *reversed(REQUIRED_COLUMNS)]
    rows = [_row() | {"notes": "anything"}]
    assert csv_to_raw(_write(tmp_path / "x.csv", rows, columns=cols), "linkedin", tmp_path / "out") == 1


def test_empty_cells_become_none(tmp_path):
    rows = [_row(first_seen="", last_seen="", still_active="", regions="", headline="  ", library_url="")]
    csv_to_raw(_write(tmp_path / "e.csv", rows), "linkedin", tmp_path / "out")
    ad = _ads(tmp_path / "out")["700100001"]
    assert ad.first_seen is None and ad.still_active is None and ad.regions == []
    assert ad.variants[0].headline is None and ad.library_url is None


def test_invalid_values_name_row_and_column_but_not_value(tmp_path):
    rows = [_row(), _row(library_id="700100009", format="hologram-SECRET", first_seen="soon-SECRET")]
    with pytest.raises(UserError) as e:
        csv_to_raw(_write(tmp_path / "bad.csv", rows), "linkedin", tmp_path / "out")
    msg = str(e.value)
    assert "row 3" in msg and "format" in msg and "first_seen" in msg
    assert "SECRET" not in msg
    assert not (tmp_path / "out").exists()  # nothing written when any row is invalid


def test_missing_library_id_is_an_error(tmp_path):
    with pytest.raises(UserError, match="row 2.*library_id"):
        csv_to_raw(_write(tmp_path / "n.csv", [_row(library_id="")]), "linkedin", tmp_path / "out")


def test_unknown_platform(tmp_path):
    with pytest.raises(UserError, match="platform"):
        csv_to_raw(_write(tmp_path / "p.csv", [_row()]), "tiktok", tmp_path / "out")


def test_not_utf8(tmp_path):
    path = tmp_path / "latin.csv"
    path.write_bytes(",".join(REQUIRED_COLUMNS).encode() + b"\r\n" + b"\xe9\xff" * 5 + b"\r\n")
    with pytest.raises(UserError, match="UTF-8"):
        csv_to_raw(path, "linkedin", tmp_path / "out")


def test_unsafe_library_ids_are_rejected(tmp_path):
    rows = [_row(library_id="a/b"), _row(library_id="../x")]
    with pytest.raises(UserError, match="row 2: library_id") as e:
        csv_to_raw(_write(tmp_path / "ids.csv", rows), "google", tmp_path / "out")
    assert "row 3: library_id" in str(e.value)


def test_case_only_collisions_get_distinct_filenames(tmp_path):
    rows = [_row(library_id="ABC"), _row(library_id="abc"), _row(library_id="xyz")]
    assert csv_to_raw(_write(tmp_path / "ids.csv", rows), "google", tmp_path / "out") == 3
    names = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert len({n.casefold() for n in names}) == 3
    assert "google_xyz.json" in names
    assert all(n.startswith(("google_ABC-", "google_abc-")) for n in names if n != "google_xyz.json")
    assert set(_ads(tmp_path / "out")) == {"ABC", "abc", "xyz"}


def test_import_then_normalize(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    rows = [_row(), _row(body="Variant two")]
    csv_to_raw(_write(tmp_path / "ads.csv", rows), "linkedin", tmp_path / "out")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {})
        report = normalize(conn, ws, tmp_path / "out", run_id, ws_root=root)
        assert report.inserted == 1
        assert conn.execute("SELECT COUNT(*) FROM variants").fetchone()[0] == 2
        assert conn.execute("SELECT destination_url_clean FROM variants LIMIT 1").fetchone()[0] == (
            "https://globex-leads.example/intent"
        )


def test_written_json_is_canonical(tmp_path):
    csv_to_raw(_write(tmp_path / "ads.csv", [_row()]), "linkedin", tmp_path / "out")
    (path,) = (tmp_path / "out").glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["provenance"]["filters"] == {"file": "ads.csv"}


def test_case_collision_with_a_file_already_in_out_dir(tmp_path):
    out = tmp_path / "out"
    csv_to_raw(_write(tmp_path / "one.csv", [_row(library_id="ABC")]), "google", out)
    assert [p.name for p in out.iterdir()] == ["google_ABC.json"]
    csv_to_raw(_write(tmp_path / "two.csv", [_row(library_id="abc")]), "google", out)
    names = sorted(p.name for p in out.iterdir())
    assert len(names) == 2 and "google_ABC.json" in names
    assert set(_ads(out)) == {"ABC", "abc"}
    # Re-importing the same ad overwrites its own file.
    csv_to_raw(_write(tmp_path / "one.csv", [_row(library_id="ABC", body="Updated")]), "google", out)
    assert len(list(out.iterdir())) == 2 and _ads(out)["ABC"].variants[0].body == "Updated"


# --- Thought Leader ads ----------------------------------------------------------------------------

TL_COLUMNS = (*REQUIRED_COLUMNS, "is_thought_leader", "author")


@pytest.mark.parametrize(("cell", "expected"), [
    ("true", True), ("TRUE", True), ("1", True), ("yes", True), (" Yes ", True),
    ("false", False), ("0", False), ("no", False), ("No", False), ("", False),
])
def test_is_thought_leader_column_sets_the_flag(tmp_path, cell, expected):
    rows = [_row(is_thought_leader=cell, author="Pat Example")]
    csv_to_raw(_write(tmp_path / "tl.csv", rows, columns=TL_COLUMNS), "linkedin", tmp_path / "out")
    assert _ads(tmp_path / "out")["700100001"].flags.thought_leader is expected


def test_thought_leader_column_is_optional(tmp_path):
    csv_to_raw(_write(tmp_path / "plain.csv", [_row()]), "linkedin", tmp_path / "out")
    assert _ads(tmp_path / "out")["700100001"].flags.thought_leader is False


def test_bad_thought_leader_value_names_row_and_column_not_value(tmp_path):
    rows = [_row(), _row(library_id="700100002", is_thought_leader="maybe-SECRET")]
    with pytest.raises(UserError) as e:
        csv_to_raw(_write(tmp_path / "tl.csv", rows, columns=TL_COLUMNS), "linkedin", tmp_path / "out")
    msg = str(e.value)
    assert "row 3: is_thought_leader" in msg and "SECRET" not in msg
    assert not (tmp_path / "out").exists()


def test_thought_leader_flag_reaches_the_ads_table(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    rows = [_row(is_thought_leader="yes", author="Pat Example"), _row(library_id="700100002", is_thought_leader="no")]
    csv_to_raw(_write(tmp_path / "tl.csv", rows, columns=TL_COLUMNS), "linkedin", tmp_path / "out")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {})
        normalize(conn, ws, tmp_path / "out", run_id, ws_root=root)
        flags = dict(conn.execute("SELECT record_id, is_thought_leader FROM ads").fetchall())
    assert flags == {"linkedin:700100001": 1, "linkedin:700100002": 0}
