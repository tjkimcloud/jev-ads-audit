import csv
import re
import shutil
from pathlib import Path

import pytest

from adsaudit import cli
from adsaudit.db.connection import database
from adsaudit.export.csv_export import export_csv, guard_cell
from adsaudit.ops.costs import record_cost
from adsaudit.ops.failures import record_failure
from adsaudit.ops.manifest import start_run

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"
TABLES = {"schema_migrations", "runs", "failures", "costs"}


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
    assert counts == {"schema_migrations": 1, "runs": 1, "failures": 2, "costs": 1}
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
    record_cost(conn, run_id, "jev", "judge", 10, "input_token", 0.5, actual_usd=-0.25)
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


def test_cli_export(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)
    ws = tmp_path / "acme"
    shutil.copytree(ACME, ws)
    code = cli.main(["-w", str(ws), "export", "--csv"])
    out, err = capsys.readouterr()
    assert code == 0, err
    folder = Path(out.strip().splitlines()[-1])
    assert folder.is_dir()
    assert folder.parent == ws / "exports"
    assert {p.stem for p in folder.glob("*.csv")} == TABLES


def test_cli_export_requires_csv_flag(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["-w", str(tmp_path), "export"])
    assert exc.value.code == 2
    assert "--csv" in capsys.readouterr().err
