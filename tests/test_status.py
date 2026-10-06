from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import _migration_files, database
from adsaudit.ops.costs import record_cost
from adsaudit.ops.failures import record_failure
from adsaudit.ops.manifest import start_run
from adsaudit.ops.status import build_status

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


@pytest.fixture
def ws_conn(tmp_path):
    ws = load_workspace(ACME)
    with database(tmp_path / "audit.db") as conn:
        yield ws, conn


def test_fresh_workspace_status(ws_conn):
    ws, conn = ws_conn
    report = build_status(ws, conn)
    assert report.workspace == "acme-demo"
    assert report.schema_version == _migration_files()[-1][0]  # the newest migration
    assert report.runs == []
    assert report.failures == {}
    assert report.costs == {}
    assert report.id_verification["Globex Leads"]["linkedin"] == "1/2 verified"
    assert report.id_verification["Globex Leads"]["google"] == "none"
    assert report.id_verification["Acme Data"]["meta"] == "1/1 verified"


def test_id_verification_covers_every_brand_and_channel(ws_conn):
    ws, conn = ws_conn
    report = build_status(ws, conn)
    assert set(report.id_verification) == {"Acme Data", "Globex Leads", "Initech Intel"}
    for per_channel in report.id_verification.values():
        assert set(per_channel) == {"linkedin", "meta", "google", "chatgpt"}
    assert report.id_verification["Initech Intel"]["meta"] == "none"
    assert report.id_verification["Initech Intel"]["chatgpt"] == "0/1 verified"


def test_runs_and_failures_show_up(ws_conn):
    ws, conn = ws_conn
    run_id = start_run(conn, ws.name, "competitor", {})
    record_failure(conn, run_id, "media", "HTTP 403", "marked_missing")
    report = build_status(ws, conn)
    assert report.runs[0]["run_id"] == run_id
    assert report.runs[0]["status"] == "running"
    assert report.failures == {"marked_missing": 1}


def test_costs_carry_reconciliation_fields(ws_conn):
    ws, conn = ws_conn
    run_id = start_run(conn, ws.name, "competitor", {})
    record_cost(conn, run_id, "jev", "judge", 1000, "input_token", 0.002)
    record_cost(conn, run_id, "jev", "judge", 500, "input_token", 0.001, actual_usd=0.0011)
    jev = build_status(ws, conn).costs["jev"]
    assert jev["estimated"] == pytest.approx(0.003)
    assert jev["actual"] == pytest.approx(0.0011)
    assert jev["reconciled_estimated"] == pytest.approx(0.001)
    assert jev["reconciled_rows"] == 1
    assert jev["total_rows"] == 2
