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

ASSUMPTIONS = {
    "assets_per_ad": 1.3,           # carousels and video keyframes push this above 1
    "pages_per_ad": 0.3,            # many ads share one landing page after URL cleaning
    "jev_requests_per_ad": 7,       # one request per element (spec 4.1)
    "jev_tokens_per_request": 900,
    "google_ads_per_call": 50,
    "all_active_ads_assumed": 30,   # per brand when sampling is "all" (Meta's active-only library)
}

COLLECT_PRICE = {
    Channel.LINKEDIN: "apify_linkedin_ad",
    Channel.META: "apify_meta_ad",
    Channel.GOOGLE: "serpapi_call",
    Channel.CHATGPT: None,  # captured by hand with PromptAds: no collection cost
}

Mode = Literal["pilot", "full"]


@dataclass
class LineItem:
    provider: str
    stage: str
    unit: str
    units: float
    usd: float
    basis: str


@dataclass
class Estimate:
    mode: Mode
    items: list[LineItem]
    ads_by_channel: dict[str, int]
    total_usd: float
    over_budget: dict[str, tuple[float, float]] = field(default_factory=dict)  # provider -> (estimate, cap)
    needs_confirmation: bool = False


def _ads_per_brand(sampling: ChannelSampling, mode: Mode) -> int:
    value = sampling.pilot_per_brand if mode == "pilot" else sampling.full_per_brand
    return ASSUMPTIONS["all_active_ads_assumed"] if value == "all" else value


def estimate(ws: Workspace, mode: Mode = "full") -> Estimate:
    items: dict[str, LineItem] = {}

    def add(price_key: str, units: float) -> None:
        price = PRICES[price_key]
        item = items.setdefault(
            price_key, LineItem(price.provider, price.stage, price.unit, 0.0, 0.0, price.basis)
        )
        item.units += units
        item.usd += units * price.usd

    brands = len(ws.brands)
    ads_by_channel: dict[str, int] = {}
    for channel in ws.channels:
        per_brand = _ads_per_brand(ws.sampling_for(channel), mode)
        ads_by_channel[channel.value] = per_brand * brands
        if channel == Channel.GOOGLE:
            add("serpapi_call", brands * math.ceil(per_brand / ASSUMPTIONS["google_ads_per_call"]))
        elif COLLECT_PRICE[channel]:
            add(COLLECT_PRICE[channel], per_brand * brands)

    total_ads = sum(ads_by_channel.values())
    add("vision_image", total_ads * ASSUMPTIONS["assets_per_ad"])
    add("firecrawl_page", total_ads * ASSUMPTIONS["pages_per_ad"])
    add("jev_input_token", total_ads * ASSUMPTIONS["jev_requests_per_ad"] * ASSUMPTIONS["jev_tokens_per_request"])
    if mode == "full":
        add("claude_profile", brands)

    line_items = list(items.values())
    total = sum(i.usd for i in line_items)
    by_provider: dict[str, float] = {}
    for item in line_items:
        by_provider[item.provider] = by_provider.get(item.provider, 0.0) + item.usd
    over = {
        provider: (spend, ws.budgets.per_run_usd[provider])
        for provider, spend in by_provider.items()
        if provider in ws.budgets.per_run_usd and spend > ws.budgets.per_run_usd[provider]
    }
    return Estimate(
        mode=mode,
        items=line_items,
        ads_by_channel=ads_by_channel,
        total_usd=total,
        over_budget=over,
        needs_confirmation=total > ws.budgets.confirm_above_usd,
    )
