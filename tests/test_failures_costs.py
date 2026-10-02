import pytest

from adsaudit.db.connection import open_db
from adsaudit.ops.costs import record_cost, totals_by_provider
from adsaudit.ops.failures import count_by_outcome, record_failure
from adsaudit.ops.manifest import start_run


@pytest.fixture
def conn_and_run(tmp_path):
    conn = open_db(tmp_path / "audit.db")
    return conn, start_run(conn, "w", "competitor", {})


def test_failures_are_recorded_and_counted(conn_and_run):
    conn, run_id = conn_and_run
    record_failure(conn, run_id, "media", "HTTP 403", "marked_missing", record="linkedin:1", attempts=2)
    record_failure(conn, run_id, "pages", "timeout", "skipped")
    record_failure(conn, run_id, "pages", "timeout", "skipped")
    assert count_by_outcome(conn) == {"marked_missing": 1, "skipped": 2}


def test_unknown_outcome_is_rejected(conn_and_run):
    conn, run_id = conn_and_run
    with pytest.raises(Exception):
        record_failure(conn, run_id, "media", "x", "ignored")


def test_cost_totals_by_provider(conn_and_run):
    conn, run_id = conn_and_run
    record_cost(conn, run_id, "jev", "judge", 1000, "input_token", 0.002)
    record_cost(conn, run_id, "jev", "judge", 500, "input_token", 0.001, actual_usd=0.0011)
    record_cost(conn, run_id, "apify", "collect", 20, "ad", 0.10)
    totals = totals_by_provider(conn)
    assert totals["jev"]["estimated"] == pytest.approx(0.003)
    assert totals["jev"]["actual"] == pytest.approx(0.0011)
    assert totals["apify"]["actual"] is None
