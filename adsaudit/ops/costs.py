"""Cost ledger: estimated cost per provider and stage, plus actuals once invoices are reconciled."""

from __future__ import annotations

import math
import sqlite3

from adsaudit.ops.manifest import utc_now
from adsaudit.ops.prices import check_bucket


def check_cost(name: str, usd: float) -> None:
    """ValueError unless usd is a finite number >= 0."""
    if not (isinstance(usd, (int, float)) and math.isfinite(usd) and usd >= 0):
        raise ValueError(f"{name} must be a finite number >= 0, got {usd!r}")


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
    check_bucket(provider)
    check_cost("estimated_usd", estimated_usd)
    if actual_usd is not None:
        check_cost("actual_usd", actual_usd)
    conn.execute(
        "INSERT INTO costs (run_id, provider, stage, units, unit, estimated_usd, actual_usd, at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, provider, stage, units, unit, estimated_usd, actual_usd, utc_now()),
    )


def totals_by_provider(conn: sqlite3.Connection) -> dict[str, dict[str, float | int | None]]:
    """Per-provider cost totals that keep partial reconciliation visible.

    - estimated: sum of estimates over all rows
    - actual: sum of reconciled actuals, None if no row is reconciled yet
    - reconciled_estimated: sum of estimates over the reconciled rows only (compare this, not
      `estimated`, against `actual`), None if no row is reconciled yet
    - reconciled_rows / total_rows: how much of the ledger the actual covers
    """
    rows = conn.execute(
        "SELECT provider, SUM(estimated_usd) AS est, SUM(actual_usd) AS act, "
        "SUM(CASE WHEN actual_usd IS NOT NULL THEN estimated_usd END) AS rec_est, "
        "COUNT(actual_usd) AS rec_rows, COUNT(*) AS total_rows "
        "FROM costs GROUP BY provider ORDER BY provider"
    )
    return {
        r["provider"]: {
            "estimated": r["est"],
            "actual": r["act"],
            "reconciled_estimated": r["rec_est"],
            "reconciled_rows": r["rec_rows"],
            "total_rows": r["total_rows"],
        }
        for r in rows
    }
