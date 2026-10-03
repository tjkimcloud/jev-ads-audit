"""Unit prices behind every cost estimate.

Only Jev's price is published (docs.typesafe.ai/models, checked 2026-10-01), plus Meta's own
Ad Library API, which is free. The rest are estimates until the pilot measures real unit
costs (spec verification item V16), and they're labeled that way wherever they're shown.

`UnitPrice.provider` is the budget bucket: the name used in `budgets.per_run_usd` and in the
cost ledger. `PROVIDER_PRICES` maps what a workspace configures in `providers` (a role such as
`google` and a provider such as `apify`) to the price that applies.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class UnitPrice:
    provider: str
    stage: str
    unit: str
    usd: float
    basis: str  # "published" or "estimate"


PRICES: dict[str, UnitPrice] = {
    "jev_input_token": UnitPrice("jev", "judge", "input_token", 0.042 / 1_000_000, "published"),
    "apify_linkedin_ad": UnitPrice("apify", "collect", "ad", 0.005, "estimate"),
    "apify_meta_ad": UnitPrice("apify", "collect", "ad", 0.00075, "estimate"),
    "apify_google_ad": UnitPrice("apify", "collect", "ad", 0.005, "estimate"),
    "meta_api_ad": UnitPrice("meta_api", "collect", "ad", 0.0, "published"),  # Ad Library API: free
    "serpapi_call": UnitPrice("serpapi", "collect", "call", 0.015, "estimate"),  # per call, per region
    "firecrawl_page": UnitPrice("firecrawl", "pages", "page", 0.002, "estimate"),
    "vision_image": UnitPrice("anthropic", "describe", "image", 0.002, "estimate"),
    "claude_profile": UnitPrice("anthropic", "synth", "brand_profile", 0.10, "estimate"),
}

# Budget buckets: the only provider names allowed in the cost ledger and in per-run caps.
BUDGET_BUCKETS: frozenset[str] = frozenset(p.provider for p in PRICES.values())


def check_bucket(provider: str) -> None:
    """ValueError unless `provider` is a budget bucket (e.g. "jev", not the role's "typesafe")."""
    if provider not in BUDGET_BUCKETS:
        raise ValueError(f"{provider!r} is not a budget bucket; use one of {sorted(BUDGET_BUCKETS)}")


# (role, provider) -> PRICES key. Roles are the `providers` keys in workspace.yaml, with
# meta_us/meta_eu collapsed to "meta". A provider missing here has no price: estimating fails.
PROVIDER_PRICES: dict[tuple[str, str], str] = {
    ("linkedin", "apify"): "apify_linkedin_ad",
    ("meta", "apify"): "apify_meta_ad",
    ("meta", "meta_api"): "meta_api_ad",
    ("google", "serpapi"): "serpapi_call",
    ("google", "apify"): "apify_google_ad",
    ("pages", "firecrawl"): "firecrawl_page",
    ("vision", "anthropic"): "vision_image",
    ("judge", "typesafe"): "jev_input_token",
}
