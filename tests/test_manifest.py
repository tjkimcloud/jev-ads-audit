import json
import sqlite3
import subprocess
import sys

import pytest

from adsaudit.db.connection import database
from adsaudit.ops import manifest
from adsaudit.ops.manifest import code_version, finish_run, latest_runs, start_run


@pytest.fixture
def conn(tmp_path):
    with database(tmp_path / "audit.db") as c:
        yield c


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


@pytest.fixture
def fresh_code_version():
    code_version.cache_clear()
    yield
    code_version.cache_clear()


@pytest.mark.parametrize("exc", [OSError("no git"), subprocess.TimeoutExpired("git", 2)])
def test_code_version_falls_back_when_git_fails(monkeypatch, fresh_code_version, exc):
    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(manifest.subprocess, "run", boom)
    assert code_version() == "0.1.0"


def test_code_version_ignores_unrelated_git_repo(monkeypatch, fresh_code_version, tmp_path):
    # Installed into some other project's tree: that repo's commit says nothing about adsaudit.
    def fake_run(cmd, **k):
        out = str(tmp_path) if "--show-toplevel" in cmd else "deadbeefcafe"
        return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")

    monkeypatch.setattr(manifest.subprocess, "run", fake_run)
    assert code_version() == "0.1.0"


def test_code_version_uses_describe_with_dirty_flag(monkeypatch, fresh_code_version):
    root = str(manifest._REPO_ROOT)
    calls = []

    def fake_run(cmd, **k):
        calls.append(cmd)
        assert k.get("timeout") == 2
        out = root if "--show-toplevel" in cmd else "1a2b3c4d5e6f-dirty"
        return subprocess.CompletedProcess(cmd, 0, stdout=out + "\n", stderr="")

    monkeypatch.setattr(manifest.subprocess, "run", fake_run)
    assert code_version() == "0.1.0+1a2b3c4d5e6f-dirty"
    assert ["git", "describe", "--always", "--dirty", "--abbrev=12"] in calls
    code_version()
    assert len(calls) == 2  # cached


def test_finish_unknown_run_raises(conn):
    with pytest.raises(ValueError, match="no-such-run"):
        finish_run(conn, "no-such-run", "succeeded")


def test_code_version_computed_at_import():
    # Fresh interpreter: importing the module must already have filled the cache.
    probe = "from adsaudit.ops import manifest; print(manifest.code_version.cache_info().currsize)"
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "1"
