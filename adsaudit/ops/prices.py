"""Unit prices behind every cost estimate.

Only Jev's price is published (docs.typesafe.ai/models, checked 2026-10-01). The rest are
estimates until the pilot measures real unit costs (spec verification item V16), and
they're labeled that way wherever they're shown.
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
    "serpapi_call": UnitPrice("serpapi", "collect", "call", 0.015, "estimate"),
    "firecrawl_page": UnitPrice("firecrawl", "pages", "page", 0.002, "estimate"),
    "vision_image": UnitPrice("anthropic", "describe", "image", 0.002, "estimate"),
    "claude_profile": UnitPrice("anthropic", "synth", "brand_profile", 0.10, "estimate"),
}
