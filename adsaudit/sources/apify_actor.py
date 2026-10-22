"""ApifyCollector: one Collector for every Apify library actor; the per-actor details live in a mapper.

For each verified advertiser ID of the brand (and each country of the region unit) it:
1. reserves `remaining x unit price` in the "apify" budget bucket (BudgetExceeded stops here),
2. runs the actor with `maxItems = remaining` and `maxTotalChargeUsd` = the reservation x HEADROOM,
   so a pay-per-result or pay-per-event actor can't bill past what was reserved by much,
3. reads at most `remaining` dataset items,
4. commits the cost: the larger of the run's `usageTotalUsd` and items x unit price (verify which
   one Apify bills for each actor during the pilot), or releases the reservation if nothing ran,
5. maps each item through the mapper and `build_record`; an item that fails is recorded in
   `skipped` with field locations only, and the rest of the batch carries on.

Ads are tied to the advertiser ID they were requested for (one actor run per ID), so a provider
that returns ads of another advertiser can't put them under the wrong brand: the mapper checks
the item's own advertiser ID where the actor exposes one.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import Any, Protocol

from pydantic import ValidationError

from adsaudit.config.schema import Brand, Channel, PlatformId, Workspace
from adsaudit.ops.estimate import EU_UK_REGIONS, EU_UNIT, HEADROOM
from adsaudit.ops.prices import PRICES, PROVIDER_PRICES
from adsaudit.ops.spend_guard import SpendGuard
from adsaudit.records import RawAd
from adsaudit.sources.apify import ApifyAuthError, ApifyClient, ApifyRunFailed
from adsaudit.sources.base import Sampling, SkippedItem, build_record, error_locations

log = logging.getLogger(__name__)

BUCKET = "apify"
STAGE = "collect"
_COUNTRY_ALIASES = {"UK": "GB", "EL": "GR"}


class MapError(ValueError):
    """An item that can't become a RawAd. The message names fields, never their values."""


class UnsupportedRegion(ValueError):
    """The actor can't be asked for this region (e.g. a bare "EU" where it needs a country)."""


class ApifyMapper(Protocol):
    platform: str
    role: str  # the `providers` role whose price applies: linkedin, meta or google
    actor_id: str
    adapter_version: str

    def build_input(self, pid: PlatformId, country: str | None, sampling: Sampling, limit: int) -> dict: ...

    def item_id(self, item: dict) -> str | None: ...

    def to_record(self, item: dict, pid: PlatformId, brand: Brand, country: str | None) -> dict: ...


def countries_for(region: str | None, regions: list[str]) -> tuple[str | None, ...]:
    """The countries to query for a region unit. None (no region filter) for unscoped channels;
    the EU unit becomes each configured EU/UK country (UK -> GB), or ("EU",) if only "EU" is set."""
    if region is None:
        return (None,)
    if region != EU_UNIT:
        return (region,)
    out: list[str] = []
    for code in regions:
        code = code.strip().upper()
        if code in EU_UK_REGIONS and code != EU_UNIT:
            code = _COUNTRY_ALIASES.get(code, code)
            if code not in out:
                out.append(code)
    return tuple(out) or (EU_UNIT,)


def _date_of(value: date | None) -> date | None:
    return value


def lookback_cutoff(months: int | None, today: date) -> date | None:
    if not months:
        return None
    year, month = divmod(today.year * 12 + today.month - 1 - months, 12)
    return date(year, month + 1, min(today.day, 28))


class ApifyCollector:
    def __init__(self, client: ApifyClient, mapper: ApifyMapper, ws: Workspace, *,
                 now: datetime | None = None, max_wait_s: float = 1800) -> None:
        self.client = client
        self.mapper = mapper
        self.platform = mapper.platform
        self._regions = list(ws.regions)
        self._now = now
        self._max_wait_s = max_wait_s
        self.skipped: list[SkippedItem] = []
        self.returned = 0  # dataset items read in the last collect()
        self.notes: list[str] = []  # last collect(): what was left out and why (no ad copy)
        self.cost_usd = 0.0  # last collect(): what was committed to the ledger

    @property
    def unit_usd(self) -> float:
        return PRICES[PROVIDER_PRICES[(self.mapper.role, "apify")]].usd

    def collect(self, brand: Brand, ids: list[PlatformId], channel: Channel, region: str | None,
                sampling: Sampling, guard: SpendGuard) -> list[RawAd]:
        self.returned, self.notes, self.cost_usd = 0, [], 0.0
        collected_at = self._now or datetime.now(UTC)
        cutoff = lookback_cutoff(sampling.lookback_months, collected_at.date())
        found: dict[str, RawAd] = {}
        too_old = 0
        for pid in ids:
            if not pid.verified:  # the stage filters these already; a collector never trusts it
                self.notes.append(f"{pid.id}: not verified, skipped")
                continue
            for country in countries_for(region, self._regions):
                remaining = sampling.limit - len(found)
                if remaining <= 0:
                    break
                try:
                    run_input = self.mapper.build_input(pid, country, sampling, remaining)
                except UnsupportedRegion as e:
                    self.notes.append(f"{pid.id} {country}: {e}")
                    continue
                items = self._run(run_input, remaining, guard)
                for index, item in enumerate(items):
                    ad = self._map(item, index, pid, brand, country, collected_at)
                    if ad is None:
                        continue
                    seen_on = ad.last_seen or ad.first_seen
                    if cutoff and seen_on and seen_on < cutoff:
                        too_old += 1
                        continue
                    if ad.library_id in found:
                        found[ad.library_id] = _merge_regions(found[ad.library_id], ad)
                    elif len(found) < sampling.limit:
                        found[ad.library_id] = ad
        if too_old:
            self.notes.append(f"{too_old} ads last seen before the {sampling.lookback_months}-month lookback, left out")
        return list(found.values())

    def _run(self, run_input: dict, remaining: int, guard: SpendGuard) -> list[dict]:
        unit = self.unit_usd
        reserved = remaining * unit
        cost_id = guard.reserve(BUCKET, reserved, stage=STAGE)
        run = None
        items: list[dict] = []
        try:
            run = self.client.run_actor(
                self.mapper.actor_id, run_input, max_items=remaining,
                max_total_charge_usd=max(reserved * HEADROOM, 0.01), max_wait_s=self._max_wait_s,
            )
            if run.dataset_id:
                items = list(self.client.dataset_items(run.dataset_id, limit=remaining))
        except ApifyRunFailed as e:
            run = e.run
            self._settle(guard, cost_id, run.usage_usd, 0, unit)
            raise
        except ApifyAuthError:
            guard.release(cost_id)
            raise
        except BaseException:
            if run is None:
                guard.release(cost_id)
            else:
                self._settle(guard, cost_id, run.usage_usd, 0, unit)
            raise
        self._settle(guard, cost_id, run.usage_usd, len(items), unit)
        self.returned += len(items)
        return items

    def _settle(self, guard: SpendGuard, cost_id: int, usage: float | None, n: int, unit: float) -> None:
        usd = max(usage or 0.0, n * unit)
        if usd <= 0 and n == 0:
            guard.release(cost_id)
            return
        guard.commit(cost_id, n, "ad", usd)
        self.cost_usd += usd

    def _map(self, item: dict, index: int, pid: PlatformId, brand: Brand, country: str | None,
             collected_at: datetime) -> RawAd | None:
        raw_id = None
        try:
            raw_id = self.mapper.item_id(item)
            record = self.mapper.to_record(item, pid, brand, country)
            filters = {"actor": self.mapper.actor_id, "advertiser_id": pid.id, "country": country}
            extra = record.pop("_unmapped", None)
            if extra:
                filters["unmapped"] = extra
            return build_record(record, source="apify", adapter_version=self.mapper.adapter_version,
                                collected_at=collected_at, filters=filters)
        except MapError as e:
            reason = str(e)
        except ValidationError as e:
            reason = "invalid record: " + error_locations(e)
        label = raw_id if isinstance(raw_id, str) and raw_id and len(raw_id) <= 128 else f"#{index}"
        self.skipped.append(SkippedItem(self.platform, brand.name, label, reason))
        return None


def _merge_regions(old: RawAd, new: RawAd) -> RawAd:
    regions = list(old.regions) + [r for r in new.regions if r not in old.regions]
    return old.model_copy(update={"regions": regions})


# --- shared mapping helpers --------------------------------------------------------------------


def text(value: Any) -> str | None:
    """A string field as text; numbers become text; anything else (lists, dicts) is None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    return None


def dig(item: Any, *path: str | int) -> Any:
    """item[path[0]][path[1]]... or None when any step is missing or of the wrong type."""
    for key in path:
        if isinstance(key, int):
            if not isinstance(item, list) or not -len(item) <= key < len(item):
                return None
        elif not isinstance(item, dict):
            return None
        else:
            if key not in item:
                return None
        item = item[key]
    return item


def first(*values: Any) -> Any:
    """The first value that isn't None or an empty string/list."""
    for v in values:
        if v not in (None, "", [], {}):
            return v
    return None


def http_url(value: Any) -> str | None:
    """An http(s) URL as text, else None."""
    value = text(value)
    if value and value.strip().lower().startswith(("https://", "http://")):
        return value.strip()
    return None


def parse_date(value: Any) -> str | None:
    """ISO date text (YYYY-MM-DD) from an ISO string, a 'Mon D, YYYY' string or a unix timestamp."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10_000_000_000 else value  # milliseconds or seconds
        try:
            return datetime.fromtimestamp(seconds, UTC).date().isoformat()
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        s = value.strip()
        if s.isdigit():
            return parse_date(int(s))
        try:
            return datetime.fromisoformat(s.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
        for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%Y/%m/%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(s, fmt).date().isoformat()
            except ValueError:
                continue
    return None


def unmapped(item: dict, mapped: set[str]) -> dict:
    """The item's top-level fields the mapper didn't use, kept in provenance.filters["unmapped"]
    (scalars only, long strings cut to 200 chars; ad copy is never put here on purpose)."""
    out: dict[str, Any] = {}
    for key, value in item.items():
        if key in mapped or not isinstance(key, str):
            continue
        if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
            out[key] = value
        elif isinstance(value, str):
            out[key] = value[:200]
        elif isinstance(value, (list, dict)):
            out[key] = f"<{type(value).__name__} of {len(value)}>"
    return out
