"""Failure log. Nothing is silently dropped: every failure is recorded with what happened next."""

from __future__ import annotations

import sqlite3

from adsaudit.ops.manifest import utc_now


def record_failure(
    conn: sqlite3.Connection,
    run_id: str,
    stage: str,
    error: str,
    outcome: str,
    record: str | None = None,
    attempts: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO failures (run_id, stage, record, error, attempts, outcome, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, stage, record, error, attempts, outcome, utc_now()),
    )


def count_by_outcome(conn: sqlite3.Connection, run_id: str | None = None) -> dict[str, int]:
    """Failure counts per outcome, across all runs or for one run."""
    if run_id is None:
        rows = conn.execute("SELECT outcome, COUNT(*) AS n FROM failures GROUP BY outcome ORDER BY outcome")
    else:
        rows = conn.execute(
            "SELECT outcome, COUNT(*) AS n FROM failures WHERE run_id = ? GROUP BY outcome ORDER BY outcome",
            (run_id,),
        )
    return {r["outcome"]: r["n"] for r in rows}
