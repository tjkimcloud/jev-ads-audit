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
    conn.commit()


def count_by_outcome(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute("SELECT outcome, COUNT(*) AS n FROM failures GROUP BY outcome ORDER BY outcome")
    return {r["outcome"]: r["n"] for r in rows}
