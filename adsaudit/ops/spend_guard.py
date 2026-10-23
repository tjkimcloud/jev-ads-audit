"""Runtime spend guard: per-run, per-provider caps enforced before each paid batch.

The pre-run estimate rests on volume assumptions (e.g. 30 active Meta ads per brand) that can be
off by 10x, so paid stages go through the guard for every batch instead of trusting the estimate.

Use `reserve` -> `commit` (or `release` if the batch didn't run) around each paid batch. A
reservation is a pending cost row inserted under `BEGIN IMMEDIATE`, so two processes or threads
can't both fit under the same remaining budget. `check` is a read-only preview that reserves
nothing; don't rely on it to stop concurrent spend.

Spend is read from the run's rows in the cost ledger on every call, so costs recorded by any code
path count immediately. A row counts at the larger of its estimate and its reconciled actual,
and never below 0. Pending reservations count at their reserved amount.

`provider` is always a budget bucket ("apify", "serpapi", "jev", ...): use `bucket_for(role, ws)`
to get it from a `providers` role instead of typing it.
"""

from __future__ import annotations

import logging
import math
import sqlite3

from adsaudit.config.schema import Channel, Workspace
from adsaudit.db.connection import transaction
from adsaudit.errors import UserError
from adsaudit.ops import estimate as _estimate
from adsaudit.ops.costs import check_cost
from adsaudit.ops.estimate import Mode, bucket_for
from adsaudit.ops.manifest import utc_now
from adsaudit.ops.prices import check_bucket

__all__ = ["BudgetExceeded", "SpendGuard", "bucket_for", "max_ads_for", "RESERVED_UNIT"]

log = logging.getLogger(__name__)

RESERVED_UNIT = "reserved"  # `unit` of a pending reservation row


class BudgetExceeded(UserError):
    """The next paid batch would take a provider past its per-run cap."""

    def __init__(self, provider: str, spent: float, next_cost_usd: float, cap: float) -> None:
        self.provider = provider
        self.spent = spent
        self.next_cost_usd = next_cost_usd
        self.cap = cap
        super().__init__(
            f"{provider} per-run cap ${cap:.2f} reached: spent ${spent:.4f}, "
            f"next batch ${next_cost_usd:.4f}; raise budgets.per_run_usd.{provider} to continue"
        )


def _fits(spent: float, cost: float, cap: float) -> bool:
    return round(spent + cost, 9) <= round(cap, 9)  # so 0.1 + 0.2 + 0.3 still fits a 0.6 cap


class SpendGuard:
    """Caps from `ws.budgets.per_run_usd`, enforced against this run's cost ledger rows."""

    def __init__(self, conn: sqlite3.Connection, run_id: str, ws: Workspace, mode: Mode) -> None:
        if mode not in ("pilot", "full"):
            raise ValueError(f"mode must be 'pilot' or 'full', got {mode!r}")
        self._conn = conn
        self._run_id = run_id
        self._ws = ws
        self._mode = mode
        self._warned: list[str] = []
        self._warned_providers: set[str] = set()

    @property
    def warnings(self) -> tuple[str, ...]:
        """Warnings recorded so far, in order (uncapped providers, once each; exceeded reservations)."""
        return tuple(self._warned)

    def _warn(self, message: str) -> None:
        self._warned.append(message)
        log.warning(message)

    def spent(self, provider: str) -> float:
        """Recorded spend (including pending reservations) for this run and provider."""
        check_bucket(provider)
        row = self._conn.execute(
            "SELECT COALESCE(SUM(MAX(estimated_usd, COALESCE(actual_usd, 0), 0)), 0) "
            "FROM costs WHERE run_id = ? AND provider = ?",
            (self._run_id, provider),
        ).fetchone()
        return float(row[0])

    def _cap(self, provider: str) -> float | None:
        check_bucket(provider)
        cap = self._ws.budgets.per_run_usd.get(provider)
        if cap is None and provider not in self._warned_providers:
            self._warned_providers.add(provider)
            self._warn(f"no per-run cap for {provider}: spending is not limited")
        return cap

    def check(self, provider: str, next_cost_usd: float) -> None:
        """Read-only preview: raise BudgetExceeded if spent + next_cost_usd > cap (equal fits).

        Reserves nothing, so it can't stop two concurrent batches; pay through `reserve`.
        """
        check_bucket(provider)
        check_cost("next_cost_usd", next_cost_usd)
        cap = self._cap(provider)
        if cap is not None:
            spent = self.spent(provider)
            if not _fits(spent, next_cost_usd, cap):
                raise BudgetExceeded(provider, spent, next_cost_usd, cap)

    def allowance(self, provider: str) -> float | None:
        """USD left under the cap for this run (never negative), or None when uncapped."""
        cap = self._cap(provider)
        if cap is None:
            return None
        return max(cap - self.spent(provider), 0.0)

    def reserve(self, provider: str, usd: float, stage: str = RESERVED_UNIT) -> int:
        """Atomically check the cap and hold `usd` as a pending cost row. Returns its cost_id.

        Raises BudgetExceeded (nothing is written) if the reservation would pass the cap.
        Must not be called inside an open `transaction()`: it opens its own.
        """
        check_bucket(provider)
        check_cost("usd", usd)
        cap = self._cap(provider)
        with transaction(self._conn):
            if cap is not None:
                spent = self.spent(provider)
                if not _fits(spent, usd, cap):
                    raise BudgetExceeded(provider, spent, usd, cap)
            cur = self._conn.execute(
                "INSERT INTO costs (run_id, provider, stage, units, unit, estimated_usd, actual_usd, at) "
                "VALUES (?, ?, ?, 0, ?, ?, NULL, ?)",
                (self._run_id, provider, stage, RESERVED_UNIT, usd, utc_now()),
            )
            return int(cur.lastrowid)

    def _pending(self, cost_id: int) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT provider, estimated_usd FROM costs WHERE cost_id = ? AND run_id = ? AND unit = ?",
            (cost_id, self._run_id, RESERVED_UNIT),
        ).fetchone()
        if row is None:
            raise ValueError(f"cost_id {cost_id} is not a pending reservation of run {self._run_id}")
        return row

    def commit(self, cost_id: int, units: float, unit: str, usd: float) -> None:
        """Turn a reservation into the batch's real cost row. Over the reservation: recorded, and warned."""
        check_cost("usd", usd)
        if unit == RESERVED_UNIT:
            raise ValueError(f"unit {RESERVED_UNIT!r} is reserved for pending rows")
        row = self._pending(cost_id)
        if round(usd, 9) > round(row["estimated_usd"], 9):
            self._warn(
                f"{row['provider']} batch (cost_id {cost_id}) exceeded its reservation: "
                f"${usd:.4f} > ${row['estimated_usd']:.4f}"
            )
        self._conn.execute(
            "UPDATE costs SET units = ?, unit = ?, estimated_usd = ?, at = ? WHERE cost_id = ?",
            (units, unit, usd, utc_now(), cost_id),
        )

    def release(self, cost_id: int) -> None:
        """Drop a reservation whose batch didn't run (or failed before costing anything)."""
        self._pending(cost_id)
        self._conn.execute("DELETE FROM costs WHERE cost_id = ?", (cost_id,))

    def max_ads(self, channel: Channel | str, brand: str) -> int:
        """Cap on ads to collect for one brand on one channel, per region unit. See `max_ads_for`."""
        return max_ads_for(self._ws, self._mode, channel, brand)


def max_ads_for(ws: Workspace, mode: Mode, channel: Channel | str, brand: str) -> int:
    """Cap on ads to collect for one brand on one channel, per region unit (see estimate.region_units).

    An explicit per-brand sample for the mode is its own cap. "all" sampling (allowed only on
    Meta) is capped at meta_all_active_ads_assumed x HEADROOM, rounded down (37 by default).
    Returns 0 when the channel isn't in the workspace or the brand has no ID on it.
    ValueError for an unknown brand or channel name.
    """
    channel = Channel(channel)
    match = next((b for b in ws.brands if b.name == brand), None)
    if match is None:
        raise ValueError(f"unknown brand {brand!r}")
    if channel not in ws.channels or not match.ids.get(channel):
        return 0
    sampling = ws.sampling_for(channel)
    value = sampling.pilot_per_brand if mode == "pilot" else sampling.full_per_brand
    if value == "all":
        # Read at call time so a changed assumption or headroom takes effect without a reimport.
        assumed = _estimate.ASSUMPTIONS.meta_all_active_ads_assumed * _estimate.HEADROOM
        return math.floor(round(assumed, 9))
    return value
