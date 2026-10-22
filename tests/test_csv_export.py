import csv
import re
import shutil
from pathlib import Path

import pytest

from adsaudit import cli
from adsaudit.db.connection import _migration_files, database
from adsaudit.export import csv_export
from adsaudit.export.csv_export import export_csv, guard_cell
from adsaudit.ops.costs import record_cost
from adsaudit.ops.failures import record_failure
from adsaudit.ops.manifest import start_run

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"
TABLES = {
    "schema_migrations", "runs", "failures", "costs",
    "advertisers", "ads", "variants", "assets", "pages", "ad_pages", "elements", "judgments", "reviews",
    "text_index_state", "searches", "search_results", "concepts", "variant_concepts",
}


def _read(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.reader(f))


@pytest.fixture
def conn(tmp_path):
    with database(tmp_path / "audit.db") as c:
        yield c


def test_every_table_exported_with_row_counts(conn, tmp_path):
    run_id = start_run(conn, "acme-demo", "competitor", {"filters": "x"})
    record_failure(conn, run_id, "media", "HTTP 403", "marked_missing")
    record_failure(conn, run_id, "pages", "timeout", "skipped")
    record_cost(conn, run_id, "jev", "judge", 1000, "input_token", 0.002)
    folder = export_csv(conn, tmp_path / "exports")
    assert {p.stem for p in folder.glob("*.csv")} == TABLES
    counts = {name: len(_read(folder / f"{name}.csv")) - 1 for name in TABLES}
    assert counts == {name: 0 for name in TABLES} | {"schema_migrations": len(_migration_files()), "runs": 1, "failures": 2, "costs": 1}
    header, row = _read(folder / "runs.csv")
    assert header[:3] == ["run_id", "workspace", "kind"]
    assert row[0] == run_id
    assert row[header.index("finished_at")] == ""  # NULL -> empty cell


def test_files_are_utf8_with_bom(conn, tmp_path):
    folder = export_csv(conn, tmp_path / "exports")
    assert (folder / "runs.csv").read_bytes().startswith(b"\xef\xbb\xbf")


def test_folder_name_is_utc_timestamp(conn, tmp_path):
    folder = export_csv(conn, tmp_path / "exports")
    assert folder.parent == tmp_path / "exports"
    assert re.fullmatch(r"\d{8}T\d{6}Z(-\d+)?", folder.name)


def test_two_exports_in_the_same_second_do_not_collide(conn, tmp_path):
    a = export_csv(conn, tmp_path / "exports")
    b = export_csv(conn, tmp_path / "exports")
    assert a != b
    assert a.is_dir() and b.is_dir()


def test_formula_injection_is_neutralised(conn, tmp_path):
    run_id = start_run(conn, "acme-demo", "competitor", {})
    record_failure(conn, run_id, "media", '=HYPERLINK("http://x")', "skipped")
    folder = export_csv(conn, tmp_path / "exports")
    header, row = _read(folder / "failures.csv")
    assert row[header.index("error")] == '\'=HYPERLINK("http://x")'


def test_negative_numbers_stay_numeric(conn, tmp_path):
    run_id = start_run(conn, "acme-demo", "competitor", {})
    # record_cost rejects negative costs; write the row directly to test the exporter alone.
    conn.execute(
        "INSERT INTO costs (run_id, provider, stage, units, unit, estimated_usd, actual_usd, at) "
        "VALUES (?, 'jev', 'judge', 10, 'input_token', 0.5, -0.25, 'x')",
        (run_id,),
    )
    folder = export_csv(conn, tmp_path / "exports")
    header, row = _read(folder / "costs.csv")
    assert row[header.index("actual_usd")] == "-0.25"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("=1+1", "'=1+1"),
        ("+1", "'+1"),
        ("-1", "'-1"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\tx", "'\tx"),
        ("\rx", "'\rx"),
        ("plain", "plain"),
        ("", ""),
        (None, ""),
        (-3, -3),
        (-0.5, -0.5),
    ],
)
def test_guard_cell(value, expected):
    assert guard_cell(value) == expected


def test_full_text_index_tables_are_not_exported(conn, tmp_path):
    # ad_text_fts is a rebuildable copy of variant text; it and its FTS5 shadow tables stay out.
    folder = export_csv(conn, tmp_path / "exports")
    assert not [p.name for p in folder.glob("ad_text_fts*")]


def test_empty_database_gives_header_only_files(tmp_path):
    with database(tmp_path / "audit.db") as c:
        c.execute("DELETE FROM schema_migrations")
        folder = export_csv(c, tmp_path / "exports")
    for name in TABLES:
        rows = _read(folder / f"{name}.csv")
        assert len(rows) == 1 and rows[0]


def test_new_tables_export_automatically(conn, tmp_path):
    conn.execute('CREATE TABLE "ad copy" (id INTEGER, body TEXT)')
    conn.execute("INSERT INTO \"ad copy\" VALUES (1, '@mention us')")
    folder = export_csv(conn, tmp_path / "exports")
    assert _read(folder / "ad copy.csv") == [["id", "body"], ["1", "'@mention us"]]


def test_failed_export_removes_partial_folder(conn, tmp_path, monkeypatch):
    run_id = start_run(conn, "acme-demo", "competitor", {})
    record_failure(conn, run_id, "media", "HTTP 403", "skipped")
    calls = {"n": 0}
    real = csv_export.guard_cell

    def flaky(value):
        calls["n"] += 1
        if calls["n"] > 20:
            raise RuntimeError("disk full")
        return real(value)

    monkeypatch.setattr(csv_export, "guard_cell", flaky)
    with pytest.raises(RuntimeError, match="disk full"):
        export_csv(conn, tmp_path / "exports")
    assert list((tmp_path / "exports").iterdir()) == []
    assert not conn.in_transaction


def test_filename_collisions_get_suffixes(conn, tmp_path):
    for name in ("ad_copy", "ad/copy", "AD?COPY"):
        conn.execute(f'CREATE TABLE "{name}" (n INTEGER)')
        conn.execute(f'INSERT INTO "{name}" VALUES (?)', (len(name) + ord(name[2]),))
    folder = export_csv(conn, tmp_path / "exports")
    stems = sorted(p.stem for p in folder.glob("*.csv") if p.stem.lower().startswith("ad_copy"))
    assert len({s.lower() for s in stems}) == 3
    assert stems == ["AD_COPY", "ad_copy-1", "ad_copy-2"]
    values = {_read(folder / f"{s}.csv")[1][0] for s in stems}
    assert len(values) == 3


@pytest.fixture
def cli_ws(tmp_path, monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)
    ws = tmp_path / "acme"
    shutil.copytree(ACME, ws)
    return ws


def _cli(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_export(capsys, cli_ws):
    assert _cli(capsys, "-w", str(cli_ws), "status")[0] == 0
    code, out, err = _cli(capsys, "-w", str(cli_ws), "export", "--csv")
    assert code == 0, err
    folder = Path(out.strip().splitlines()[-1])
    assert folder.is_dir()
    assert folder.parent == cli_ws / "exports"
    assert {p.stem for p in folder.glob("*.csv")} == TABLES


def test_cli_export_refuses_without_database(capsys, cli_ws):
    code, _, err = _cli(capsys, "-w", str(cli_ws), "export", "--csv")
    assert code == 2
    assert err.strip() == (
        f"error: no database yet at {cli_ws / 'audit.db'}; run a command that records data first"
    )
    assert not (cli_ws / "audit.db").exists()
    assert not (cli_ws / "exports").exists()


def test_cli_export_when_exports_is_a_file(capsys, cli_ws):
    _cli(capsys, "-w", str(cli_ws), "status")
    (cli_ws / "exports").write_text("not a folder")
    code, _, err = _cli(capsys, "-w", str(cli_ws), "export", "--csv")
    assert code == 2
    assert err.startswith("error: File exists: ") or err.startswith("error: Not a directory: ")
    assert str(cli_ws / "exports") in err
    assert "Traceback" not in err


def test_cli_export_into_read_only_exports_dir(capsys, cli_ws):
    _cli(capsys, "-w", str(cli_ws), "status")
    exports = cli_ws / "exports"
    exports.mkdir()
    exports.chmod(0o500)
    try:
        code, _, err = _cli(capsys, "-w", str(cli_ws), "export", "--csv")
    finally:
        exports.chmod(0o700)
    assert code == 2
    assert err.startswith("error: Permission denied: ")
    assert str(exports) in err


def test_cli_export_requires_csv_flag(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["-w", str(tmp_path), "export"])
    assert exc.value.code == 2
    assert "--csv" in capsys.readouterr().err


def test_export_help_mentions_spreadsheet_caveats(capsys):
    with pytest.raises(SystemExit):
        cli.main(["export", "--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "apostrophe" in help_text
    assert "reformat" in help_text
