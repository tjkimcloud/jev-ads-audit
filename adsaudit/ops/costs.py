"""Cost ledger: estimated cost per provider and stage, plus actuals once invoices are reconciled."""

from __future__ import annotations

import sqlite3

from adsaudit.ops.manifest import utc_now


def record_cost(
    conn: sqlite3.Connection,
    run_id: str,
    provider: str,
    stage: str,
    units: float,
    unit: str,
    estimated_usd: float,
    actual_usd: float | None = None,
) -> None:
    conn.execute(
        "INSERT INTO costs (run_id, provider, stage, units, unit, estimated_usd, actual_usd, at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, provider, stage, units, unit, estimated_usd, actual_usd, utc_now()),
    )
    conn.commit()


def totals_by_provider(conn: sqlite3.Connection) -> dict[str, dict[str, float | None]]:
    """Estimated total per provider; actual is None until at least one invoice line is reconciled."""
    rows = conn.execute(
        "SELECT provider, SUM(estimated_usd) AS est, SUM(actual_usd) AS act "
        "FROM costs GROUP BY provider ORDER BY provider"
    )
    return {r["provider"]: {"estimated": r["est"], "actual": r["act"]} for r in rows}
