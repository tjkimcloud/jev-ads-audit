import json
import sqlite3

import pytest

from adsaudit.db.connection import open_db
from adsaudit.ops.manifest import code_version, finish_run, latest_runs, start_run


@pytest.fixture
def conn(tmp_path):
    return open_db(tmp_path / "audit.db")


def test_start_run_records_manifest(conn):
    run_id = start_run(conn, "acme-demo", "competitor", {"channels": ["linkedin"], "jev_model": "jev-1.13.0"})
    row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert row["status"] == "running"
    assert row["finished_at"] is None
    assert json.loads(row["manifest"])["jev_model"] == "jev-1.13.0"
    assert row["code_version"].startswith("0.1.0")


def test_finish_run_sets_status_and_time(conn):
    run_id = start_run(conn, "acme-demo", "competitor", {})
    finish_run(conn, run_id, "succeeded")
    row = conn.execute("SELECT status, finished_at FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    assert row["status"] == "succeeded"
    assert row["finished_at"] is not None


def test_invalid_status_is_rejected(conn):
    run_id = start_run(conn, "acme-demo", "competitor", {})
    with pytest.raises(sqlite3.IntegrityError):
        finish_run(conn, run_id, "done-ish")


def test_latest_runs_newest_first(conn):
    first = start_run(conn, "w", "competitor", {})
    second = start_run(conn, "w", "own", {})
    assert [r["run_id"] for r in latest_runs(conn, 5)] == [second, first]


def test_code_version_starts_with_package_version():
    assert code_version().startswith("0.1.0")
