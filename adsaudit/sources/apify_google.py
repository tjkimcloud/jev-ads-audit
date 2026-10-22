"""Google Ads Transparency Center via the Apify actor silva95gustavo/google-ads-scraper (pay per ad).

Input: one advertiser URL per legal-entity ID and region
(`https://adstransparency.google.com/advertiser/AR...?region=US`), `resultsLimit` = the sample
size, details on, no OCR and no asset re-hosting (both slower or billed extra).

Output item -> RawAd:
  creativeId -> library_id; adLibraryUrl -> library_url; advertiserName -> advertiser.name;
  format -> format (TEXT search, IMAGE display, VIDEO youtube; anything else is skipped);
  firstShown/lastShown -> first_seen/last_seen; regionStats[].regionCode -> regions;
  the surfaces in regionStats[].surfaceServingStats[] -> sub_platform ("search,youtube"), so
  Search, YouTube and Display stay apart in reports.
  Each variations[] entry is a variant: description, cta -> cta_text, clickUrl ->
  destination_url, imageUrl as an image (for TEXT ads the image is the rendered text ad, which
  the vision step reads). Without variations, previewUrl is the one image.
Not documented by the actor, handled defensively (verify on the first live run): a variation's
`headline` (text, or a list stored as `headlines`), `headlines`, `displayUrl`, and
`videoUrl`; there is no active flag, so still_active stays unknown.
An item whose advertiserId isn't the requested one is skipped.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from adsaudit.config.schema import Brand, PlatformId
from adsaudit.sources.apify_actor import MapError, Unsupported, first, http_url, parse_date, text, unmapped
from adsaudit.sources.base import Sampling

ACTOR_ID = "silva95gustavo/google-ads-scraper"
ADAPTER_VERSION = "apify_google/1"
CENTER = "https://adstransparency.google.com"

FORMATS = {"TEXT": "search", "IMAGE": "display", "VIDEO": "youtube"}
_MAPPED = {
    "adLibraryUrl", "advertiserId", "advertiserName", "creativeId", "firstShown", "lastShown", "format",
    "previewUrl", "regionStats", "variations",
}


def _headlines(v: dict) -> tuple[str | None, list[str]]:
    """(headline, headlines): a list goes to `headlines` so a "|" inside one never splits it."""
    many = v.get("headlines")
    one = v.get("headline")
    if isinstance(many, list):
        return None, [t for t in (text(h) for h in many) if t]
    if isinstance(one, list):
        return None, [t for t in (text(h) for h in one) if t]
    return text(one), []


def _variant(v: dict, fmt: str) -> dict:
    headline, headlines = _headlines(v)
    assets = []
    video = http_url(v.get("videoUrl"))
    image = http_url(v.get("imageUrl"))
    if video:
        assets.append({"kind": "video", "position": 0, "source_url": video})
    if image:
        assets.append({"kind": "image", "position": len(assets), "source_url": image})
    return {
        "headline": headline, "headlines": headlines, "description": text(v.get("description")),
        "cta_text": text(v.get("cta")), "display_url": text(v.get("displayUrl")),
        "destination_url": http_url(v.get("clickUrl")), "assets": assets,
    }


def _surfaces(item: dict) -> list[str]:
    out: list[str] = []
    for region in item.get("regionStats") or []:
        for stat in (region.get("surfaceServingStats") or []) if isinstance(region, dict) else []:
            code = text(stat.get("surfaceCode")) if isinstance(stat, dict) else None
            if code and code.lower() not in out:
                out.append(code.lower())
    return out


class GoogleMapper:
    platform = "google"
    role = "google"
    actor_id = ACTOR_ID
    adapter_version = ADAPTER_VERSION

    def build_input(self, pid: PlatformId, country: str | None, sampling: Sampling, limit: int) -> dict:
        if pid.kind != "legal_entity" or not pid.id.startswith("AR"):
            raise Unsupported("Google collection needs the Transparency Center advertiser ID (AR...)")
        if country == "EU":
            raise Unsupported("Google collection needs a country code; list EU countries one by one in regions")
        query = urllib.parse.urlencode({"region": country or "anywhere"})
        return {"startUrls": [{"url": f"{CENTER}/advertiser/{urllib.parse.quote(pid.id)}?{query}"}],
                "resultsLimit": limit, "skipDetails": False, "shouldDownloadAssets": False,
                "shouldDownloadPreviews": False, "ocr": False}

    def item_id(self, item: dict) -> str | None:
        return text(item.get("creativeId"))

    def to_record(self, item: dict, pid: PlatformId, brand: Brand, country: str | None) -> dict:
        creative = self.item_id(item)
        if not creative:
            raise MapError("creativeId: missing")
        advertiser = text(item.get("advertiserId"))
        if advertiser and advertiser != pid.id:
            raise MapError("advertiserId: an ad of another advertiser than the one requested")
        raw_format = (text(item.get("format")) or "").upper()
        fmt = FORMATS.get(raw_format)
        if fmt is None:
            raise MapError("format: missing" if not raw_format else "format: unknown value")
        variations = [v for v in (item.get("variations") or []) if isinstance(v, dict)]
        variants = [_variant(v, fmt) for v in variations]
        if not variants:
            preview = http_url(item.get("previewUrl"))
            variants = [{"assets": [{"kind": "image", "position": 0, "source_url": preview}] if preview else []}]
        regions = []
        for r in item.get("regionStats") or []:
            code = text(r.get("regionCode")) if isinstance(r, dict) else None
            if code and code not in regions:
                regions.append(code)
        extra: dict[str, Any] = unmapped(item, _MAPPED)
        extra["preview_url"] = http_url(item.get("previewUrl"))
        return {
            "platform": "google",
            "library_id": creative,
            "sub_platform": ",".join(_surfaces(item)) or None,
            "advertiser": {"name": text(item.get("advertiserName")) or brand.name, "platform_id": pid.id,
                           "kind": pid.kind},
            "library_url": http_url(item.get("adLibraryUrl"))
            or f"{CENTER}/advertiser/{pid.id}/creative/{urllib.parse.quote(creative)}",
            "format": fmt,
            "regions": regions or ([country] if country else []),
            "first_seen": parse_date(item.get("firstShown")),
            "last_seen": parse_date(item.get("lastShown")),
            "variants": variants,
            "_unmapped": extra,
        }


def library_url(pid: PlatformId) -> str:
    return f"{CENTER}/advertiser/{urllib.parse.quote(pid.id)}?region=anywhere"
