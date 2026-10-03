"""Pre-run cost estimate: records x stages x unit prices, checked against workspace budgets.

Volume assumptions are explicit constants so the estimate can be audited and, after the
pilot, replaced with measured ratios.

Counting rules:
- Prices come from the provider each role is configured with in `providers` (see
  `adsaudit.ops.prices.PROVIDER_PRICES`). An unknown key or provider fails the estimate.
- A brand counts on a channel only if it has an ID there; the rest are listed in
  `Estimate.brands_without_ids`.
- Meta and Google are collected once per region unit (`region_units`): each non-EU region
  on its own, plus one unit for all EU/UK regions. Meta's EU unit uses `providers.meta_eu`,
  every other unit `providers.meta_us`. The per-brand sample applies per region unit, which
  overcounts ads that run in several regions (safe for an estimate).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from adsaudit.config.schema import Channel, ChannelSampling, Workspace
from adsaudit.errors import UserError
from adsaudit.ops.prices import PRICES, PROVIDER_PRICES


@dataclass(frozen=True)
class Assumptions:
    default_assets_per_ad: float = 1.3  # carousels and video keyframes push this above 1
    default_pages_per_ad: float = 0.3   # many ads share one landing page after URL cleaning
    # Google's per-brand sample spans search, YouTube and display ads. Search ads are text only.
    google_search_share: float = 0.5
    google_search_assets_per_ad: float = 0.0
    google_non_search_assets_per_ad: float = 1.3
    chatgpt_assets_per_ad: float = 1.0  # one screenshot per captured ad
    chatgpt_pages_per_ad: float = 1.0   # one landing page per captured ad
    jev_requests_per_ad: int = 7        # one request per element (spec 4.1)
    jev_tokens_per_request: int = 900
    google_ads_per_call: int = 50
    meta_all_active_ads_assumed: int = 30  # per brand when Meta sampling is "all" (active-only library)

    @property
    def assets_per_ad(self) -> Mapping[Channel, float]:
        google = (
            self.google_search_share * self.google_search_assets_per_ad
            + (1 - self.google_search_share) * self.google_non_search_assets_per_ad
        )
        return MappingProxyType({
            Channel.LINKEDIN: self.default_assets_per_ad,
            Channel.META: self.default_assets_per_ad,
            Channel.GOOGLE: google,
            Channel.CHATGPT: self.chatgpt_assets_per_ad,
        })

    @property
    def pages_per_ad(self) -> Mapping[Channel, float]:
        return MappingProxyType({
            Channel.LINKEDIN: self.default_pages_per_ad,
            Channel.META: self.default_pages_per_ad,
            Channel.GOOGLE: self.default_pages_per_ad,
            Channel.CHATGPT: self.chatgpt_pages_per_ad,
        })


ASSUMPTIONS = Assumptions()

# Estimates are padded before they gate anything: prices and volumes are unmeasured until the pilot.
HEADROOM = 1.25

VOLUME_NOTE = "volume ratios are pre-pilot estimates"

# The `providers` keys a workspace may set. meta_us/meta_eu are both priced as role "meta".
PROVIDER_KEYS = ("linkedin", "meta_us", "meta_eu", "google", "pages", "vision", "judge")

# Region codes collected as the single EU unit (Meta's EU library covers them; UK is grouped in).
EU_UK_REGIONS = frozenset({
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "EL", "HU", "IE",
    "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO", "SK", "SI", "ES", "SE",
    "EU", "UK", "GB",
})
EU_UNIT = "EU"

REGION_SCOPED = (Channel.META, Channel.GOOGLE)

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
    # channel -> brand names with no ID there (not counted on that channel)
    brands_without_ids: Mapping[str, tuple[str, ...]] = field(default_factory=lambda: MappingProxyType({}))


def region_units(regions: Iterable[str]) -> tuple[str, ...]:
    """Each distinct non-EU region (upper-cased, in order), then "EU" once if any EU/UK region is set."""
    units: list[str] = []
    eu = False
    for region in regions:
        code = region.strip().upper()
        if code in EU_UK_REGIONS:
            eu = True
        elif code not in units:
            units.append(code)
    return (*units, EU_UNIT) if eu else tuple(units)


def meta_provider_key(unit: str) -> str:
    """The `providers` key that collects Meta ads for a region unit."""
    return "meta_eu" if unit == EU_UNIT else "meta_us"


def _role(key: str) -> str:
    return "meta" if key in ("meta_us", "meta_eu") else key


def _check_providers(providers: Mapping[str, str]) -> None:
    # Every configured entry is checked, used or not, so a typo can't wait for a later run.
    unknown = sorted(k for k in providers if k not in PROVIDER_KEYS)
    if unknown:
        raise EstimateConfigError(
            f"unknown providers key(s) {unknown}; expected some of {list(PROVIDER_KEYS)}"
        )
    for key, provider in providers.items():
        if (_role(key), provider) not in PROVIDER_PRICES:
            raise EstimateConfigError(
                f"providers.{key}: no price for provider {provider!r}; known: {_known(key)}"
            )


def _known(key: str) -> list[str]:
    return sorted(p for role, p in PROVIDER_PRICES if role == _role(key))


def _price_key(ws: Workspace, key: str) -> str:
    provider = ws.providers.get(key)
    if provider is None:
        raise EstimateConfigError(f"providers.{key} is not set; set it to one of {_known(key)}")
    return PROVIDER_PRICES[(_role(key), provider)]


def bucket_for(role: str, ws: Workspace) -> str:
    """The budget bucket a `providers` role spends from, e.g. "judge" -> "jev", "meta_eu" -> "meta_api".

    ValueError for a name that isn't a role; EstimateConfigError if the role's provider is
    unset or has no price.
    """
    if role not in PROVIDER_KEYS:
        raise ValueError(f"unknown role {role!r}; expected one of {list(PROVIDER_KEYS)}")
    _check_providers(ws.providers)
    return PRICES[_price_key(ws, role)].provider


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
    _check_providers(ws.providers)
    units_by_region = region_units(ws.regions)
    if not units_by_region:
        raise EstimateConfigError("regions is empty; list at least one region, e.g. [US]")
    raw_units: dict[str, float] = {}

    def add(price_key: str, units: float) -> None:
        raw_units[price_key] = raw_units.get(price_key, 0.0) + units

    ads_by_channel: dict[str, int] = {}
    without_ids: dict[str, tuple[str, ...]] = {}
    notes: list[str] = []
    images = pages = 0.0
    for channel in ws.channels:
        sampling = ws.sampling_for(channel)
        _check_all_sampling(channel, sampling)
        per_brand, assumed = _ads_per_brand(sampling, mode)
        if assumed:
            notes.append(
                f"{channel.value}: {per_brand} active ads/brand assumed (sampling 'all')"
            )
        missing = tuple(b.name for b in ws.brands if not b.ids.get(channel))
        if missing:
            without_ids[channel.value] = missing
        brands = len(ws.brands) - len(missing)
        ads = 0
        for unit in units_by_region if channel in REGION_SCOPED else (None,):
            ads += per_brand * brands
            if channel == Channel.LINKEDIN:
                add(_price_key(ws, "linkedin"), per_brand * brands)
            elif channel == Channel.META:
                add(_price_key(ws, meta_provider_key(unit)), per_brand * brands)
            elif channel == Channel.GOOGLE:
                key = _price_key(ws, "google")
                if PRICES[key].unit == "call":
                    add(key, brands * math.ceil(per_brand / ASSUMPTIONS.google_ads_per_call))
                else:
                    add(key, per_brand * brands)
            # chatgpt: captured by hand with PromptAds, no collection cost
        ads_by_channel[channel.value] = ads
        images += ads * ASSUMPTIONS.assets_per_ad[channel]
        pages += ads * ASSUMPTIONS.pages_per_ad[channel]

    if Channel.GOOGLE in ws.channels:
        notes.append(
            f"google: {ASSUMPTIONS.google_search_share:.0%} of ads assumed search (no image); "
            f"{ASSUMPTIONS.assets_per_ad[Channel.GOOGLE]:g} images/ad"
        )
    if Channel.GOOGLE in ws.channels and EU_UNIT in units_by_region:
        notes.append("Google EU counted as one region unit")
    uk = {"UK", "GB"} & {r.strip().upper() for r in ws.regions}
    if Channel.META in ws.channels and uk and ws.providers.get("meta_eu") == "meta_api":
        notes.append("UK Meta ads assumed covered by the Meta Ad Library API (verify)")
    if any(c in REGION_SCOPED for c in ws.channels):
        notes.append(
            f"regions {', '.join(units_by_region)} (EU/UK regions collected once): "
            "meta and google collected per region"
        )

    total_ads = sum(ads_by_channel.values())
    add(_price_key(ws, "vision"), images)
    add(_price_key(ws, "pages"), pages)
    add(
        _price_key(ws, "judge"),
        total_ads * ASSUMPTIONS.jev_requests_per_ad * ASSUMPTIONS.jev_tokens_per_request,
    )
    if mode == "full":
        add("claude_profile", len(ws.brands))  # synthesis profiles every brand, IDs or not

    line_items = []
    for key, units in raw_units.items():
        price = PRICES[key]
        whole = _ceil(units)
        if whole == 0:
            continue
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
        uncapped=tuple(sorted(p for p, spend in by_provider.items() if spend > 0 and p not in caps)),
        unknown_budget_keys=tuple(sorted(k for k in caps if k not in known)),
        assumptions_used=(*notes, VOLUME_NOTE),
        brands_without_ids=MappingProxyType(without_ids),
    )
