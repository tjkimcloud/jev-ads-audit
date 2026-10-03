"""Pre-run cost estimate: records x stages x unit prices, checked against workspace budgets.

Volume assumptions are explicit constants so the estimate can be audited and, after the
pilot, replaced with measured ratios.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from adsaudit.config.schema import Channel, ChannelSampling, Workspace
from adsaudit.errors import UserError
from adsaudit.ops.prices import PRICES


@dataclass(frozen=True)
class Assumptions:
    assets_per_ad: float = 1.3          # carousels and video keyframes push this above 1
    pages_per_ad: float = 0.3           # many ads share one landing page after URL cleaning
    jev_requests_per_ad: int = 7        # one request per element (spec 4.1)
    jev_tokens_per_request: int = 900
    google_ads_per_call: int = 50
    meta_all_active_ads_assumed: int = 30  # per brand when Meta sampling is "all" (active-only library)


ASSUMPTIONS = Assumptions()

# Estimates are padded before they gate anything: prices and volumes are unmeasured until the pilot.
HEADROOM = 1.25

VOLUME_NOTE = "volume ratios are pre-pilot estimates"

COLLECT_PRICE = {
    Channel.LINKEDIN: "apify_linkedin_ad",
    Channel.META: "apify_meta_ad",
    Channel.GOOGLE: "serpapi_call",
    Channel.CHATGPT: None,  # captured by hand with PromptAds: no collection cost
}

Mode = Literal["pilot", "full"]


class EstimateConfigError(UserError):
    """The workspace (or the requested mode) can't be estimated as configured."""


@dataclass(frozen=True)
class LineItem:
    key: str  # the PRICES key, so e.g. two apify rows are distinguishable
    provider: str
    stage: str
    unit: str
    units: int
    usd: float
    basis: str


@dataclass(frozen=True)
class Estimate:
    mode: Mode
    items: tuple[LineItem, ...]
    ads_by_channel: Mapping[str, int]
    total_usd: float        # raw, from rounded-up units
    gated_total_usd: float  # total_usd x HEADROOM; what confirmation is checked against
    # provider -> (padded spend, cap)
    over_budget: Mapping[str, tuple[float, float]] = field(default_factory=lambda: MappingProxyType({}))
    needs_confirmation: bool = False
    uncapped: tuple[str, ...] = ()  # providers with cost but no per_run_usd entry
    unknown_budget_keys: tuple[str, ...] = ()  # per_run_usd keys matching no known provider
    assumptions_used: tuple[str, ...] = ()  # volume assumptions applied, shown next to the estimate


def _check_all_sampling(channel: Channel, sampling: ChannelSampling) -> None:
    # Checked for both modes so a pilot run can't hide a "full" value that would fail later.
    if channel != Channel.META and "all" in (sampling.pilot_per_brand, sampling.full_per_brand):
        raise EstimateConfigError(f"set an explicit count for {channel.value} until the pilot measures volume")


def _ads_per_brand(sampling: ChannelSampling, mode: Mode) -> tuple[int, bool]:
    """Ads per brand, and whether the "all" assumption was applied."""
    value = sampling.pilot_per_brand if mode == "pilot" else sampling.full_per_brand
    if value == "all":
        return ASSUMPTIONS.meta_all_active_ads_assumed, True
    return value, False


def _ceil(x: float) -> int:
    return math.ceil(round(x, 9))  # round first so 6.000000000000001 doesn't become 7


def estimate(ws: Workspace, mode: Mode = "full") -> Estimate:
    if mode not in ("pilot", "full"):
        raise EstimateConfigError(f"mode must be 'pilot' or 'full', got {mode!r}")
    raw_units: dict[str, float] = {}

    def add(price_key: str, units: float) -> None:
        raw_units[price_key] = raw_units.get(price_key, 0.0) + units

    brands = len(ws.brands)
    ads_by_channel: dict[str, int] = {}
    notes: list[str] = []
    for channel in ws.channels:
        sampling = ws.sampling_for(channel)
        _check_all_sampling(channel, sampling)
        per_brand, assumed = _ads_per_brand(sampling, mode)
        if assumed:
            notes.append(
                f"{channel.value}: {per_brand} active ads/brand assumed (sampling 'all')"
            )
        ads_by_channel[channel.value] = per_brand * brands
        if channel == Channel.GOOGLE:
            add("serpapi_call", brands * math.ceil(per_brand / ASSUMPTIONS.google_ads_per_call))
        elif COLLECT_PRICE[channel]:
            add(COLLECT_PRICE[channel], per_brand * brands)

    total_ads = sum(ads_by_channel.values())
    add("vision_image", total_ads * ASSUMPTIONS.assets_per_ad)
    add("firecrawl_page", total_ads * ASSUMPTIONS.pages_per_ad)
    add("jev_input_token", total_ads * ASSUMPTIONS.jev_requests_per_ad * ASSUMPTIONS.jev_tokens_per_request)
    if mode == "full":
        add("claude_profile", brands)

    line_items = []
    for key, units in raw_units.items():
        price = PRICES[key]
        whole = _ceil(units)
        line_items.append(
            LineItem(key, price.provider, price.stage, price.unit, whole, whole * price.usd, price.basis)
        )
    total = sum(i.usd for i in line_items)
    gated_total = total * HEADROOM
    by_provider: dict[str, float] = {}
    for item in line_items:
        by_provider[item.provider] = by_provider.get(item.provider, 0.0) + item.usd
    caps = ws.budgets.per_run_usd
    over = {}
    for provider, spend in by_provider.items():
        padded = spend * HEADROOM
        if provider in caps and padded > caps[provider]:
            over[provider] = (padded, caps[provider])
    known = {p.provider for p in PRICES.values()}
    return Estimate(
        mode=mode,
        items=tuple(line_items),
        ads_by_channel=MappingProxyType(ads_by_channel),
        total_usd=total,
        gated_total_usd=gated_total,
        over_budget=MappingProxyType(over),
        needs_confirmation=gated_total > ws.budgets.confirm_above_usd,
        uncapped=tuple(sorted(p for p in by_provider if p not in caps)),
        unknown_budget_keys=tuple(sorted(k for k in caps if k not in known)),
        assumptions_used=(*notes, VOLUME_NOTE),
    )
