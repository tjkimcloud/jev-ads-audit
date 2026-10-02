"""Pre-run cost estimate: records x stages x unit prices, checked against workspace budgets.

Volume assumptions are explicit constants so the estimate can be audited and, after the
pilot, replaced with measured ratios.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from adsaudit.config.schema import Channel, ChannelSampling, Workspace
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

COLLECT_PRICE = {
    Channel.LINKEDIN: "apify_linkedin_ad",
    Channel.META: "apify_meta_ad",
    Channel.GOOGLE: "serpapi_call",
    Channel.CHATGPT: None,  # captured by hand with PromptAds: no collection cost
}

Mode = Literal["pilot", "full"]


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
    ads_by_channel: dict[str, int]
    total_usd: float        # raw, from rounded-up units
    gated_total_usd: float  # total_usd x HEADROOM; what confirmation is checked against
    over_budget: dict[str, tuple[float, float]] = field(default_factory=dict)  # provider -> (padded spend, cap)
    needs_confirmation: bool = False
    uncapped: tuple[str, ...] = ()  # providers with cost but no per_run_usd entry
    unknown_budget_keys: tuple[str, ...] = ()  # per_run_usd keys matching no known provider


def _ads_per_brand(channel: Channel, sampling: ChannelSampling, mode: Mode) -> int:
    value = sampling.pilot_per_brand if mode == "pilot" else sampling.full_per_brand
    if value != "all":
        return value
    if channel == Channel.META:
        return ASSUMPTIONS.meta_all_active_ads_assumed
    raise ValueError(f"set an explicit count for {channel.value} until the pilot measures volume")


def _ceil(x: float) -> int:
    return math.ceil(round(x, 9))  # round first so 6.000000000000001 doesn't become 7


def estimate(ws: Workspace, mode: Mode = "full") -> Estimate:
    if mode not in ("pilot", "full"):
        raise ValueError(f"mode must be 'pilot' or 'full', got {mode!r}")
    raw_units: dict[str, float] = {}

    def add(price_key: str, units: float) -> None:
        raw_units[price_key] = raw_units.get(price_key, 0.0) + units

    brands = len(ws.brands)
    ads_by_channel: dict[str, int] = {}
    for channel in ws.channels:
        per_brand = _ads_per_brand(channel, ws.sampling_for(channel), mode)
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
        ads_by_channel=ads_by_channel,
        total_usd=total,
        gated_total_usd=gated_total,
        over_budget=over,
        needs_confirmation=gated_total > ws.budgets.confirm_above_usd,
        uncapped=tuple(sorted(p for p in by_provider if p not in caps)),
        unknown_budget_keys=tuple(sorted(k for k in caps if k not in known)),
    )
