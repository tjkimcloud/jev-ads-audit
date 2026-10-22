"""collect: library collectors -> raw RawAd JSON files in <workspace>/raw/<run_id>/ (normalize reads them next).

Planning (`plan_collect`, free, no network) decides what to ask for:
- channels and brands from workspace.yaml, optionally narrowed with --channels / --brands;
- only VERIFIED advertiser IDs are collected. Unverified ones are listed and skipped: confirm
  them first with `adsaudit resolve`;
- Meta and Google are collected per region unit (each non-EU region, plus one EU unit), LinkedIn
  once; the provider is the one `providers` names for the channel (meta_us / meta_eu by unit);
- the sample per brand x channel x unit is the mode's sampling value, capped by the spend
  guard's max_ads ("all" on Meta = the active-ads assumption x headroom);
- the estimate is sample x the provider's unit price. ChatGPT is captured by hand (PromptAds)
  and providers without a collector yet (meta_api, serpapi) are listed as not collected.

Running (`collect`) calls each collector, records unmappable items and failed provider runs in
`failures` (stage "collect"), merges an ad seen in several regions into one record, writes one
JSON file per ad, logs available vs collected counts, and runs the canary against the previous
collection (warn, or halt before normalize). An authentication error or the Apify spend cap
stops the stage; any other provider failure skips that one brand x channel x unit.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from adsaudit.config.schema import Brand, Channel, PlatformId, Workspace
from adsaudit.errors import UserError
from adsaudit.ops.estimate import REGION_SCOPED, meta_provider_key, region_units
from adsaudit.ops.failures import record_failure
from adsaudit.ops.prices import PRICES, PROVIDER_PRICES
from adsaudit.ops.spend_guard import BudgetExceeded, SpendGuard, max_ads_for
from adsaudit.paths import WorkspacePaths
from adsaudit.records import RawAd, dump_raw_ad
from adsaudit.sources.apify import ApifyAuthError, ApifyError
from adsaudit.sources.base import (
    Collector,
    Sampling,
    check_canary,
    empty_rates,
    load_previous_rates,
    write_collect_log,
)
from adsaudit.sources.csv_import import _filenames

STAGE = "collect"
COLLECT_LOG_DIR = "collect"
SUPPORTED = {"apify"}  # providers with a collector in this version


def _role(channel: Channel, unit: str | None) -> str:
    return meta_provider_key(unit) if channel == Channel.META else channel.value


@dataclass(frozen=True)
class PlanItem:
    brand: str
    channel: str
    region: str | None  # region unit; None for LinkedIn
    ids: tuple[PlatformId, ...]
    limit: int
    provider: str
    unit_usd: float

    @property
    def est_usd(self) -> float:
        return self.limit * self.unit_usd

    @property
    def label(self) -> str:
        return f"{self.brand} / {self.channel}" + (f" / {self.region}" if self.region else "")


@dataclass
class CollectPlan:
    mode: str
    items: list[PlanItem] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)  # "brand / channel / id (kind)"
    not_collected: list[str] = field(default_factory=list)  # channels/providers without a collector

    @property
    def est_usd(self) -> float:
        return sum(i.est_usd for i in self.items)

    def lines(self) -> list[str]:
        out = [f"Collect plan ({self.mode}): {len(self.items)} brand x channel x region batches, "
               f"up to {sum(i.limit for i in self.items)} ads, estimated ${self.est_usd:.4f}"]
        for i in self.items:
            out.append(f"  {i.label}: up to {i.limit} ads via {i.provider} "
                       f"({len(i.ids)} ID{'s' if len(i.ids) != 1 else ''}), ~${i.est_usd:.4f}")
        for u in self.unverified:
            out.append(f"  skipped, not verified: {u} (confirm with `adsaudit resolve`)")
        for n in self.not_collected:
            out.append(f"  not collected: {n}")
        return out


def _pick(names: list[str] | None, known: list[str], what: str) -> set[str] | None:
    if names is None:
        return None
    unknown = [n for n in names if n not in known]
    if unknown:
        raise UserError(f"unknown {what}: {', '.join(unknown)}; workspace has {', '.join(known)}")
    return set(names)


def plan_collect(ws: Workspace, mode: str, *, channels: list[str] | None = None,
                 brands: list[str] | None = None) -> CollectPlan:
    if mode not in ("pilot", "full"):
        raise UserError(f"mode must be pilot or full, got {mode!r}")
    want_channels = _pick(channels, [c.value for c in ws.channels], "channel(s)")
    want_brands = _pick(brands, [b.name for b in ws.brands], "brand(s)")
    plan = CollectPlan(mode)
    noted: set[str] = set()
    for channel in ws.channels:
        if want_channels is not None and channel.value not in want_channels:
            continue
        if channel == Channel.CHATGPT:
            plan.not_collected.append("chatgpt: captured by hand with PromptAds (no library to collect)")
            continue
        for brand in ws.brands:
            if want_brands is not None and brand.name not in want_brands:
                continue
            ids = brand.ids.get(channel) or []
            verified = tuple(p for p in ids if p.verified)
            plan.unverified += [f"{brand.name} / {channel.value} / {p.id} ({p.kind})" for p in ids if not p.verified]
            if not verified:
                continue
            limit = max_ads_for(ws, mode, channel, brand.name)
            for unit in region_units(ws.regions) if channel in REGION_SCOPED else (None,):
                role = _role(channel, unit)
                provider = ws.providers.get(role)
                if provider not in SUPPORTED:
                    note = (f"{channel.value}" + (f" {unit}" if unit else "") +
                            f": provider {provider or '(not set)'} for providers.{role} has no collector yet")
                    if note not in noted:
                        noted.add(note)
                        plan.not_collected.append(note)
                    continue
                price = PRICES[PROVIDER_PRICES[("meta" if channel == Channel.META else role, provider)]]
                plan.items.append(PlanItem(brand.name, channel.value, unit, verified, limit, provider, price.usd))
    return plan


@dataclass
class CollectReport:
    batches: int = 0
    collected: int = 0  # distinct ads written
    returned: int = 0  # provider items read
    skipped_items: int = 0  # items that could not be mapped (in failures)
    failed_batches: int = 0  # provider runs that failed (in failures)
    files: int = 0
    cost_usd: float = 0.0
    raw_dir: Path | None = None
    warnings: list[str] = field(default_factory=list)
    counts: list[dict] = field(default_factory=list)

    def summary(self) -> str:
        parts = [f"{self.batches} batches", f"{self.collected} ads collected", f"{self.returned} returned"]
        if self.skipped_items:
            parts.append(f"{self.skipped_items} items skipped")
        if self.failed_batches:
            parts.append(f"{self.failed_batches} batches failed")
        parts.append(f"cost ${self.cost_usd:.4f}")
        return "collect: " + ", ".join(parts)


def _available(requested: int, returned: int) -> str:
    """Available vs collected: a full sample means at least that many exist."""
    return f">={returned}" if returned >= requested else str(returned)


def collect(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    plan: CollectPlan,
    *,
    ws_root: Path,
    collectors: Mapping[str, Collector],
    guard: SpendGuard,
    ignore_canary: bool = False,
    out: Callable[[str], None] = lambda line: None,
) -> CollectReport:
    paths = WorkspacePaths(Path(ws_root))
    raw_dir = paths.raw / run_id
    raw_dir.mkdir(parents=True, exist_ok=True)
    report = CollectReport(raw_dir=raw_dir)
    brands: dict[str, Brand] = {b.name: b for b in ws.brands}
    ads: dict[str, RawAd] = {}
    sampling_of = {c: ws.sampling_for(c) for c in ws.channels}

    for item in plan.items:
        channel = Channel(item.channel)
        collector = collectors.get(item.channel)
        if collector is None:
            raise UserError(f"no collector for {item.channel}")
        report.batches += 1
        limit = min(item.limit, guard.max_ads(channel, item.brand))
        lookback = sampling_of[channel].lookback_months if channel != Channel.META else None
        sampling = Sampling(limit=limit, lookback_months=lookback, mode=plan.mode)
        before = len(collector.skipped)
        counts = {"brand": item.brand, "channel": item.channel, "region": item.region, "requested": limit}
        try:
            got = collector.collect(brands[item.brand], list(item.ids), channel, item.region, sampling, guard)
        except (ApifyAuthError, BudgetExceeded):
            raise
        except ApifyError as e:
            report.failed_batches += 1
            record_failure(conn, run_id, STAGE, str(e), "skipped", record=item.label)
            out(f"warning: {item.label}: {e}")
            counts.update(returned=getattr(collector, "returned", 0), collected=0, failed=True)
            report.counts.append(counts)
            report.cost_usd += getattr(collector, "cost_usd", 0.0)
            continue
        got = got[:limit]
        returned = getattr(collector, "returned", len(got))
        report.returned += returned
        report.cost_usd += getattr(collector, "cost_usd", 0.0)
        for skipped in collector.skipped[before:]:
            report.skipped_items += 1
            record_failure(conn, run_id, STAGE, skipped.reason, "skipped", record=f"{skipped.platform}:{skipped.item}")
        for ad in got:
            key = ad.record_id
            if key in ads:
                merged = list(ads[key].regions) + [r for r in ad.regions if r not in ads[key].regions]
                ads[key] = ads[key].model_copy(update={"regions": merged})
            else:
                ads[key] = ad
        notes = list(getattr(collector, "notes", []))
        counts.update(returned=returned, collected=len(got), skipped=len(collector.skipped) - before,
                      available=_available(limit, returned), notes=notes)
        report.counts.append(counts)
        for note in notes:
            out(f"note: {item.label}: {note}")

    by_platform: dict[str, list[RawAd]] = {}
    for ad in ads.values():
        by_platform.setdefault(ad.platform, []).append(ad)
    existing = {p.name for p in raw_dir.iterdir()}
    for platform, group in by_platform.items():
        names = _filenames(platform, [a.library_id for a in group], existing)
        for ad in group:
            (raw_dir / names[ad.library_id]).write_text(dump_raw_ad(ad), encoding="utf-8", newline="\n")
            report.files += 1
    report.collected = len(ads)

    log_dir = paths.root / COLLECT_LOG_DIR
    rates = empty_rates(ads.values())
    report.warnings = check_canary(rates, load_previous_rates(log_dir, before=run_id), ignore=ignore_canary)
    write_collect_log(log_dir, run_id, rates, report.counts)  # only after the canary passed
    return report


def build_collectors(ws: Workspace, plan: CollectPlan, client_factory: Callable[[], object] | None = None) -> dict[str, Collector]:
    """Apify collectors for the channels the plan needs (reads APIFY_TOKEN only if it needs any)."""
    from adsaudit.sources.apify import ApifyClient
    from adsaudit.sources.apify_actor import ApifyCollector
    from adsaudit.sources.apify_google import GoogleMapper
    from adsaudit.sources.apify_linkedin import LinkedInMapper
    from adsaudit.sources.apify_meta import MetaMapper

    needed = {i.channel for i in plan.items if i.provider == "apify"}
    if not needed:
        return {}
    client = client_factory() if client_factory else ApifyClient.from_env()
    mappers = {"linkedin": LinkedInMapper, "meta": MetaMapper, "google": GoogleMapper}
    return {ch: ApifyCollector(client, mappers[ch](), ws) for ch in sorted(needed)}
