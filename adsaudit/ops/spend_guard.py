"""Runtime spend guard: re-checks recorded spend against per-provider caps before each paid batch.

The pre-run estimate rests on volume assumptions (e.g. 30 active Meta ads per brand) that can be
off by 10x, so paid stages ask the guard before every batch instead of trusting the estimate.

Spend is read from the run's rows in the cost ledger every time, so costs recorded by any code
path count immediately. A row counts at the larger of its estimate and its reconciled actual.
"""

from __future__ import annotations

import logging
import math
import sqlite3

from adsaudit.config.schema import Channel, Workspace
from adsaudit.errors import UserError
from adsaudit.ops.estimate import ASSUMPTIONS, HEADROOM, Mode

log = logging.getLogger(__name__)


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


def _same_or_below(a: float, b: float) -> bool:
    return round(a, 9) <= round(b, 9)  # so 0.1 + 0.2 + 0.3 still fits a 0.6 cap


class SpendGuard:
    """Per-run, per-provider caps from `ws.budgets.per_run_usd`.

    `provider` is the budget bucket name used in the cost ledger and in `per_run_usd`
    (e.g. "apify", "serpapi", "jev"), not the `providers` role.
    """

    def __init__(self, conn: sqlite3.Connection, run_id: str, ws: Workspace, mode: Mode = "full") -> None:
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
        """Warnings recorded so far (one per uncapped provider), in order."""
        return tuple(self._warned)

    def spent(self, provider: str) -> float:
        """Recorded spend for this run and provider."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(MAX(estimated_usd, COALESCE(actual_usd, 0))), 0) "
            "FROM costs WHERE run_id = ? AND provider = ?",
            (self._run_id, provider),
        ).fetchone()
        return float(row[0])

    def _cap(self, provider: str) -> float | None:
        cap = self._ws.budgets.per_run_usd.get(provider)
        if cap is None and provider not in self._warned_providers:
            self._warned_providers.add(provider)
            message = f"no per-run cap for {provider}: spending is not limited"
            self._warned.append(message)
            log.warning(message)
        return cap

    def check(self, provider: str, next_cost_usd: float) -> None:
        """Raise BudgetExceeded if recorded spend + next_cost_usd would exceed the cap (equal is fine)."""
        if not next_cost_usd >= 0:  # also rejects NaN
            raise ValueError(f"next_cost_usd must be >= 0, got {next_cost_usd!r}")
        cap = self._cap(provider)
        if cap is None:
            return
        spent = self.spent(provider)
        if not _same_or_below(spent + next_cost_usd, cap):
            raise BudgetExceeded(provider, spent, next_cost_usd, cap)

    def allowance(self, provider: str) -> float | None:
        """USD left under the cap for this run (never negative), or None when uncapped."""
        cap = self._cap(provider)
        if cap is None:
            return None
        return max(cap - self.spent(provider), 0.0)

    def max_ads(self, channel: Channel | str, brand: str) -> int:
        """Most ads to collect for one brand on one channel, per region unit.

        "all" sampling (Meta only) is capped at meta_all_active_ads_assumed x HEADROOM, rounded
        down; an explicit count is its own cap. 0 when the channel isn't configured or the brand
        has no ID on it.
        """
        channel = Channel(channel)
        match = next((b for b in self._ws.brands if b.name == brand), None)
        if match is None:
            raise ValueError(f"unknown brand {brand!r}")
        if channel not in self._ws.channels or not match.ids.get(channel):
            return 0
        sampling = self._ws.sampling_for(channel)
        value = sampling.pilot_per_brand if self._mode == "pilot" else sampling.full_per_brand
        if value == "all":
            return math.floor(round(ASSUMPTIONS.meta_all_active_ads_assumed * HEADROOM, 9))
        return value
