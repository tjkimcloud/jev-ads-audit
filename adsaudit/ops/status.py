"""Workspace status: schema version, recent runs, failures, cost ledger and advertiser-ID checks."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import current_version
from adsaudit.ops.costs import totals_by_provider
from adsaudit.ops.failures import count_by_outcome
from adsaudit.ops.manifest import latest_runs


@dataclass(frozen=True)
class StatusReport:
    workspace: str
    schema_version: str | None
    runs: list[dict]
    failures: dict[str, int]
    # provider -> totals_by_provider() fields (estimated, actual, reconciled_*, *_rows)
    costs: dict[str, dict[str, float | int | None]]
    # brand -> channel -> "N/M verified" or "none"
    id_verification: dict[str, dict[str, str]]


def _id_verification(ws: Workspace) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for brand in ws.brands:
        per_channel = {}
        for channel in ws.channels:
            ids = brand.ids.get(channel, [])
            per_channel[channel.value] = (
                f"{sum(1 for i in ids if i.verified)}/{len(ids)} verified" if ids else "none"
            )
        out[brand.name] = per_channel
    return out


def build_status(ws: Workspace, conn: sqlite3.Connection, run_limit: int = 5) -> StatusReport:
    return StatusReport(
        workspace=ws.name,
        schema_version=current_version(conn),
        runs=[dict(r) for r in latest_runs(conn, run_limit)],
        failures=count_by_outcome(conn),
        costs=totals_by_provider(conn),
        id_verification=_id_verification(ws),
    )
