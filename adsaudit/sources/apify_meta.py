"""Meta Ad Library (US / non-EU) via Apify's official actor apify/facebook-ads-scraper (pay per ad).

Input: one Ad Library URL per page and country (`view_all_page_id`, `country`,
`active_status=active`: the library only shows active commercial ads outside the EU anyway),
`resultsLimit` = the sample size. Results appear only at the end of the run.

Output item -> RawAd:
  adArchiveID -> library_id; library_url = https://www.facebook.com/ads/library/?id=<id>;
  pageName -> advertiser.name; startDate(Formatted)/endDate(Formatted) -> first_seen/last_seen;
  isActive -> still_active; snapshot.byline (or disclaimerLabel) -> paid_by;
  snapshot.brandedContent -> partnership flag; publisherPlatform[] -> provenance (placements).
  snapshot.displayFormat -> format: IMAGE image, VIDEO video, CAROUSEL carousel, TEXT text,
  DCO (dynamic creative, "multiple versions") -> one variant per card, and the ad's format is
  video when its first card has a video, else image. Anything else is skipped.
  Copy: snapshot.body.text, title -> headline, linkDescription -> description, ctaText,
  caption -> display_url, linkUrl -> destination_url. Template placeholders such as
  "{{product.brand}}" (DCO ads) are treated as empty; the real copy is on the cards.
  Media: snapshot.images[] (originalImageUrl, else resizedImageUrl), snapshot.videos[]
  (videoHdUrl/videoSdUrl plus videoPreviewImageUrl as an image), carousel cards with their own
  title and linkUrl.
An item whose pageID isn't the requested page is skipped (Instagram-account IDs aren't checked).
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any

from adsaudit.config.schema import Brand, PlatformId
from adsaudit.sources.apify_actor import MapError, Unsupported, dig, first, http_url, parse_date, text, unmapped
from adsaudit.sources.base import Sampling

ACTOR_ID = "apify/facebook-ads-scraper"
ADAPTER_VERSION = "apify_meta/1"
LIBRARY = "https://www.facebook.com/ads/library/"

FORMATS = {"IMAGE": "image", "VIDEO": "video", "CAROUSEL": "carousel", "TEXT": "text"}
_PLACEHOLDER = re.compile(r"\{\{[^}]*\}\}")
_MAPPED = {
    "adArchiveID", "adArchiveId", "pageID", "pageId", "pageName", "snapshot", "startDate", "startDateFormatted",
    "endDate", "endDateFormatted", "isActive", "publisherPlatform", "collationCount", "collationId",
}


def _copy(value: Any) -> str | None:
    """Ad text, or None for a template placeholder such as {{product.name}}."""
    value = text(value)
    if value is None or _PLACEHOLDER.search(value):
        return None
    return value


def _body(snapshot: dict) -> str | None:
    body = snapshot.get("body")
    return _copy(body.get("text") if isinstance(body, dict) else body)


def _video_assets(videos: list, start: int) -> list[dict]:
    out = []
    for v in videos:
        if not isinstance(v, dict):
            continue
        video = http_url(first(v.get("videoHdUrl"), v.get("videoSdUrl")))
        preview = http_url(v.get("videoPreviewImageUrl"))
        if video or preview:
            out.append({"kind": "video", "position": start + len(out), "source_url": video or preview})
        if video and preview:
            out.append({"kind": "image", "position": start + len(out), "source_url": preview})
    return out


def _image_url(d: dict) -> str | None:
    return http_url(first(d.get("originalImageUrl"), d.get("resizedImageUrl"), d.get("watermarkedResizedImageUrl")))


def _card_variant(card: dict) -> dict:
    assets = _video_assets([card], 0)
    if not assets and _image_url(card):
        assets = [{"kind": "image", "position": 0, "source_url": _image_url(card)}]
    return {
        "body": _copy(card.get("body")), "headline": _copy(card.get("title")),
        "description": _copy(card.get("linkDescription")), "cta_text": _copy(card.get("ctaText")),
        "display_url": _copy(card.get("caption")), "destination_url": http_url(card.get("linkUrl")), "assets": assets,
    }


class MetaMapper:
    platform = "meta"
    role = "meta"
    actor_id = ACTOR_ID
    adapter_version = ADAPTER_VERSION

    def build_input(self, pid: PlatformId, country: str | None, sampling: Sampling, limit: int) -> dict:
        if pid.kind != "page" or not pid.id.isdigit():
            raise Unsupported("Meta collection needs the numeric Facebook page ID (view_all_page_id)")
        if country in (None, "EU"):
            raise Unsupported("Meta collection needs a country code; list EU countries one by one in regions")
        query = urllib.parse.urlencode({
            "active_status": "active", "ad_type": "all", "country": country, "media_type": "all",
            "search_type": "page", "view_all_page_id": pid.id,
        })
        return {"startUrls": [{"url": f"{LIBRARY}?{query}"}], "resultsLimit": limit, "activeStatus": "active",
                "isDetailsPerAd": False, "includeAboutPage": False}

    def item_id(self, item: dict) -> str | None:
        return text(first(item.get("adArchiveID"), item.get("adArchiveId")))

    def to_record(self, item: dict, pid: PlatformId, brand: Brand, country: str | None) -> dict:
        ad_id = self.item_id(item)
        if not ad_id:
            raise MapError("adArchiveID: missing")
        snapshot = item.get("snapshot")
        if not isinstance(snapshot, dict):
            raise MapError("snapshot: missing")
        page = text(first(item.get("pageID"), item.get("pageId"), snapshot.get("pageId")))
        if pid.kind == "page" and page and page != pid.id:
            raise MapError("pageID: an ad of another page than the one requested")
        display = (text(snapshot.get("displayFormat")) or "").upper()
        cards = [c for c in (snapshot.get("cards") or []) if isinstance(c, dict)]
        ad_text = {
            "body": _body(snapshot), "headline": _copy(snapshot.get("title")),
            "description": _copy(snapshot.get("linkDescription")), "cta_text": _copy(snapshot.get("ctaText")),
            "display_url": _copy(snapshot.get("caption")), "destination_url": http_url(snapshot.get("linkUrl")),
        }
        if display == "DCO":
            if not cards:
                raise MapError("snapshot.cards: a multiple-version ad without versions")
            variants = []
            for card in cards:
                v = _card_variant(card)
                for key, value in ad_text.items():  # a card without its own copy falls back to the ad's
                    v[key] = v[key] if v[key] is not None else value
                variants.append(v)
            fmt = "video" if any(a["kind"] == "video" for a in variants[0]["assets"]) else "image"
        elif display in FORMATS:
            fmt = FORMATS[display]
            if fmt == "carousel":
                assets = [
                    {"kind": "carousel_card", "position": i, "source_url": _image_url(c) or http_url(c.get("videoPreviewImageUrl")),
                     "headline": _copy(c.get("title")), "destination_url": http_url(c.get("linkUrl"))}
                    for i, c in enumerate(cards)
                ]
            else:
                images = [{"kind": "image", "position": i, "source_url": _image_url(d)}
                          for i, d in enumerate(d for d in (snapshot.get("images") or []) if isinstance(d, dict) and _image_url(d))]
                assets = images + _video_assets(snapshot.get("videos") or [], len(images))
                if not assets and cards:  # some single-media ads carry their media on one card
                    assets = _card_variant(cards[0])["assets"]
            variants = [{**ad_text, "assets": assets}]
        else:
            raise MapError("snapshot.displayFormat: missing" if not display else "snapshot.displayFormat: unknown value")

        placements = [p.lower() for p in (item.get("publisherPlatform") or []) if isinstance(p, str)]
        extra = unmapped(item, _MAPPED)
        extra.update({"placements": placements, "collation_count": item.get("collationCount"),
                      "display_format": display or None})
        return {
            "platform": "meta",
            "library_id": ad_id,
            "advertiser": {"name": text(first(item.get("pageName"), snapshot.get("pageName"))) or brand.name,
                           "platform_id": pid.id, "kind": pid.kind},
            "library_url": f"{LIBRARY}?id={ad_id}",
            "format": fmt,
            "regions": [country] if country else [],
            "first_seen": parse_date(first(item.get("startDateFormatted"), item.get("startDate"))),
            "last_seen": parse_date(first(item.get("endDateFormatted"), item.get("endDate"))),
            "still_active": item.get("isActive") if isinstance(item.get("isActive"), bool) else None,
            "paid_by": text(first(snapshot.get("byline"), snapshot.get("disclaimerLabel"))),
            "flags": {"partnership": bool(dig(item, "snapshot", "brandedContent"))},
            "variants": variants,
            "_unmapped": extra,
        }


def library_url(pid: PlatformId) -> str:
    query = urllib.parse.urlencode({"active_status": "all", "ad_type": "all", "country": "ALL",
                                    "search_type": "page", "view_all_page_id": pid.id})
    return f"{LIBRARY}?{query}"
