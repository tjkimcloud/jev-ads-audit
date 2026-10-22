"""What every library collector shares: the Collector protocol, record building, and the canary.

A collector turns one brand's verified advertiser IDs on one channel (and one region unit, for
region-scoped channels) into canonical RawAd records. It must:

- produce RawAd records only through `build_record`, which cleans every string (Windows and old
  Mac line breaks become "\\n", other control characters are dropped: normalize rejects them),
  fills `provenance` and validates the record;
- never return more than `sampling.limit` ads;
- pay through the spend guard: `guard.reserve` before a paid call, then `commit` (or `release`);
- record items it could not map in `skipped` (with field locations, never values) instead of
  failing the whole batch.

The canary (spec 2, "General") compares how often key fields come back empty with the previous
collection. A provider that silently changes its output format shows up as a jump: a moderate
jump warns, a big one halts before anything is normalized (`--ignore-canary` overrides).
Rates are kept per run in `<workspace>/collect/<run_id>.json`, next to the available vs
collected counts.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from pydantic import ValidationError

from adsaudit.config.schema import Brand, Channel, PlatformId
from adsaudit.errors import UserError
from adsaudit.ops.spend_guard import SpendGuard
from adsaudit.records import RawAd

# --- the protocol ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Sampling:
    """How many ads to take for one brand x channel x region unit, and from how far back."""

    limit: int  # never return more than this (already capped by guard.max_ads)
    lookback_months: int | None = None  # None: no date filter (Meta: active ads only anyway)
    mode: str = "pilot"


@dataclass(frozen=True)
class SkippedItem:
    """A provider item that could not become a RawAd. `reason` holds locations, never values."""

    platform: str
    brand: str
    item: str  # the provider's ad id when it had one, else "#<index>"
    reason: str


class Collector(Protocol):
    platform: str
    skipped: list[SkippedItem]

    def collect(
        self,
        brand: Brand,
        ids: list[PlatformId],
        channel: Channel,
        region: str | None,
        sampling: Sampling,
        guard: SpendGuard,
    ) -> list[RawAd]: ...


# --- text cleaning and record building ---------------------------------------------------------

_LINE_BREAKS = re.compile(r"\r\n?|[\x0b\x0c]")


def clean_text(text: str) -> str:
    """"\\r\\n", "\\r", vertical tab and form feed -> "\\n"; other control characters except tab dropped."""
    text = _LINE_BREAKS.sub("\n", text)
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")


def clean_tree(value: Any) -> Any:
    """clean_text applied to every string inside dicts and lists."""
    if isinstance(value, str):
        return clean_text(value)
    if isinstance(value, dict):
        return {k: clean_tree(v) for k, v in value.items()}
    if isinstance(value, list):
        return [clean_tree(v) for v in value]
    return value


def build_record(
    data: Mapping[str, Any],
    *,
    source: str,
    adapter_version: str,
    collected_at: datetime,
    filters: Mapping[str, Any] | None = None,
) -> RawAd:
    """Clean, fill provenance and validate one record. Raises pydantic.ValidationError."""
    record = clean_tree(dict(data))
    record["provenance"] = {
        "source": source,
        "adapter_version": adapter_version,
        "collected_at": collected_at,
        "filters": clean_tree(dict(filters or {})),
    }
    return RawAd.model_validate(record)


def error_locations(exc: ValidationError, limit: int = 5) -> str:
    """'loc: type; ...' for a validation error, never the input values."""
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    parts = [f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['type']}" for e in errors[:limit]]
    if len(errors) > limit:
        parts.append(f"... and {len(errors) - limit} more")
    return "; ".join(parts)


# --- canary ------------------------------------------------------------------------------------

KEY_FIELDS = ("body", "headline", "cta_text", "destination_url", "media", "first_seen")
CANARY_MIN_ADS = 5  # fewer ads than this in either run: too noisy to compare
CANARY_WARN = 0.25  # empty share rose by at least this much (absolute): warn
CANARY_HALT = 0.5  # ... by at least this much: halt


class CanaryHalt(UserError):
    """A key field suddenly came back empty far more often than last time: the format likely changed."""


def _empty(ad: RawAd, name: str) -> bool:
    if name == "first_seen":
        return ad.first_seen is None
    if name == "media":
        return not any(a.source_url for v in ad.variants for a in v.assets)
    if name == "headline":
        return not any(v.headline or v.headlines for v in ad.variants)
    return not any(getattr(v, name) for v in ad.variants)


def empty_rates(ads: Iterable[RawAd]) -> dict[str, dict[str, Any]]:
    """platform -> {"n": ads, "empty": {field: share of ads with that field empty in every variant}}."""
    by_platform: dict[str, list[RawAd]] = {}
    for ad in ads:
        by_platform.setdefault(ad.platform, []).append(ad)
    return {
        platform: {"n": len(group), "empty": {f: sum(_empty(a, f) for a in group) / len(group) for f in KEY_FIELDS}}
        for platform, group in sorted(by_platform.items())
    }


def check_canary(
    current: Mapping[str, Any], previous: Mapping[str, Any] | None, *, ignore: bool = False
) -> list[str]:
    """Warnings for fields whose empty share jumped since the previous run. Raises CanaryHalt on a
    big jump unless `ignore` (then the halt is reported as a warning)."""
    if not previous:
        return []
    warnings: list[str] = []
    halts: list[str] = []
    for platform, now in sorted(current.items()):
        before = previous.get(platform)
        if not before or now["n"] < CANARY_MIN_ADS or before["n"] < CANARY_MIN_ADS:
            continue
        for name in KEY_FIELDS:
            was, is_ = before["empty"].get(name, 0.0), now["empty"].get(name, 0.0)
            jump = round(is_ - was, 9)
            if jump < CANARY_WARN:
                continue
            line = f"canary: {platform} {name} empty in {is_:.0%} of ads (previous run {was:.0%})"
            (halts if jump >= CANARY_HALT and not ignore else warnings).append(line)
    if halts:
        raise CanaryHalt(
            "; ".join(halts) + ". The provider's output format probably changed, so nothing was normalized. "
            "Inspect the raw files, then rerun with --ignore-canary if the data is right."
        )
    return warnings


def write_collect_log(folder: Path, run_id: str, rates: Mapping[str, Any], counts: list[dict]) -> Path:
    """Save this run's empty-field rates and available vs collected counts."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run_id}.json"
    path.write_text(json.dumps({"run_id": run_id, "rates": rates, "counts": counts}, indent=2) + "\n", encoding="utf-8")
    return path


def load_previous_rates(folder: Path, *, before: str) -> dict[str, Any] | None:
    """Per platform, the rates of the newest logged run earlier than `before` that collected it."""
    folder = Path(folder)
    if not folder.is_dir():
        return None
    out: dict[str, Any] = {}
    for path in sorted(folder.glob("*.json"), reverse=True):  # run ids sort by time
        if path.stem >= before:
            continue
        try:
            rates = json.loads(path.read_text(encoding="utf-8")).get("rates") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for platform, value in rates.items():
            out.setdefault(platform, value)
    return out or None


@dataclass
class CollectCounts:
    """Available vs collected for one brand x channel x region unit (spec 2.5)."""

    brand: str
    channel: str
    region: str | None
    requested: int
    returned: int = 0  # items the provider returned
    collected: int = 0  # valid RawAds kept
    skipped: int = 0
    notes: list[str] = field(default_factory=list)
