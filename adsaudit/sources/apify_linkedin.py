"""LinkedIn Ad Library via the Apify actor memo23/linkedin-ads-scraper (pay per ad; see docs/providers/apify.md).

Input: one ad-library search URL per company (`companyIds=<numeric id>`), `maxItems` and
`maxItemsPerSearch` = the sample size, `scrapeAdDetails` on (payer, dates; same price), and the
lookback as `startDate`/`endDate`. LinkedIn IDs in workspace.yaml must be the numeric company ID
(the number in the company's ad library URL); slugs are skipped with a note.

Output item -> RawAd:
  adId -> library_id; adLibraryUrl -> library_url; advertiserName -> advertiser.name;
  format -> format (SINGLE_IMAGE image, VIDEO video, CAROUSEL carousel, DOCUMENT document, TEXT text,
  SPOTLIGHT spotlight, EVENT event, MESSAGE/CONVERSATION message; anything else is skipped);
  body, headline, ctas[0] -> cta_text, clickUrl -> destination_url; firstShownAt/lastShownAt;
  adStatus == ACTIVE -> still_active; paidBy -> paid_by.
  Media: imageUrls[] (or imageUrl) as images, carousel cards or document pages by format;
  videoUrl as the video plus videoPosterUrl/imageUrl as an image (the frame the media stage can
  download); advertiserLogo as the logo.
Not documented by the actor, handled defensively (verify on the first live run):
  - thought leader: advertiserUrl pointing at a member (/in/) page, or an isThoughtLeader flag;
  - carousel cards with their own title/link: a `cards` list of objects, if the actor returns one;
  - message sender: `sender` / `senderName`; lead forms: `leadGenForm` / `isLeadGenForm`.
An ad whose advertiserUrl names another company than the one requested is skipped.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any

from adsaudit.config.schema import Brand, PlatformId
from adsaudit.sources.apify_actor import MapError, Unsupported, first, http_url, lookback_cutoff, parse_date, text, unmapped
from adsaudit.sources.base import Sampling

ACTOR_ID = "memo23/linkedin-ads-scraper"
ADAPTER_VERSION = "apify_linkedin/1"
LIBRARY_SEARCH = "https://www.linkedin.com/ad-library/search"
LIBRARY_DETAIL = "https://www.linkedin.com/ad-library/detail/"

FORMATS = {
    "SINGLE_IMAGE": "image", "IMAGE": "image", "VIDEO": "video", "CAROUSEL": "carousel", "DOCUMENT": "document",
    "TEXT": "text", "SPOTLIGHT": "spotlight", "EVENT": "event", "MESSAGE": "message", "CONVERSATION": "message",
    "SPONSORED_MESSAGE": "message", "SPONSORED_INMAIL": "message",
}
_COMPANY = re.compile(r"/company/(\d+)")
_MAPPED = {
    "adId", "adLibraryUrl", "advertiserName", "advertiserUrl", "advertiserLogo", "adStatus", "format", "headline",
    "body", "ctas", "clickUrl", "imageUrl", "imageUrls", "videoUrl", "videoPosterUrl", "paidBy", "firstShownAt",
    "lastShownAt", "cards", "sender", "senderName", "isThoughtLeader", "leadGenForm", "isLeadGenForm",
}


def _images(item: dict) -> list[str]:
    urls = [http_url(u) for u in (item.get("imageUrls") or []) if http_url(u)] if isinstance(item.get("imageUrls"), list) else []
    if not urls and http_url(item.get("imageUrl")):
        urls = [http_url(item.get("imageUrl"))]
    return list(dict.fromkeys(urls))


def _cards(item: dict) -> list[dict]:
    cards = item.get("cards")
    if isinstance(cards, list) and cards and all(isinstance(c, dict) for c in cards):
        return [
            {"kind": "carousel_card", "position": i,
             "source_url": http_url(first(c.get("imageUrl"), c.get("image"))),
             "headline": text(first(c.get("title"), c.get("headline"))),
             "destination_url": http_url(first(c.get("clickUrl"), c.get("url"), c.get("link")))}
            for i, c in enumerate(cards)
        ]
    return [{"kind": "carousel_card", "position": i, "source_url": u} for i, u in enumerate(_images(item))]


def _assets(item: dict, fmt: str) -> list[dict]:
    if fmt == "carousel":
        assets = _cards(item)
    elif fmt == "document":
        assets = [{"kind": "document_page", "position": i, "source_url": u} for i, u in enumerate(_images(item))]
    elif fmt == "video":
        assets = []
        video = http_url(item.get("videoUrl"))
        poster = http_url(first(item.get("videoPosterUrl"), item.get("imageUrl")))
        if video or poster:
            assets.append({"kind": "video", "position": 0, "source_url": video or poster})
        if video and poster:
            assets.append({"kind": "image", "position": 1, "source_url": poster})
    else:
        assets = [{"kind": "image", "position": i, "source_url": u} for i, u in enumerate(_images(item))]
    logo = http_url(item.get("advertiserLogo"))
    if logo:
        assets.append({"kind": "logo", "position": len(assets), "source_url": logo})
    return assets


class LinkedInMapper:
    platform = "linkedin"
    role = "linkedin"
    actor_id = ACTOR_ID
    adapter_version = ADAPTER_VERSION

    def __init__(self, today: date | None = None) -> None:
        self._today = today

    def build_input(self, pid: PlatformId, country: str | None, sampling: Sampling, limit: int) -> dict:
        if not pid.id.isdigit():
            raise Unsupported(
                "LinkedIn collection needs the numeric company ID (the number in the company's ad library "
                "URL, companyIds=...); a page slug can't be searched exactly"
            )
        url = f"{LIBRARY_SEARCH}?companyIds={pid.id}" + (f"&countries={country}" if country else "")
        run_input: dict[str, Any] = {
            "startUrls": [url], "maxItems": limit, "maxItemsPerSearch": limit,
            "scrapeAdDetails": True, "includeEmployerBranding": False,
        }
        if country:
            run_input["countries"] = [country]
        today = self._today or datetime.now(UTC).date()
        cutoff = lookback_cutoff(sampling.lookback_months, today)
        if cutoff:
            run_input["startDate"], run_input["endDate"] = cutoff.isoformat(), today.isoformat()
        return run_input

    def item_id(self, item: dict) -> str | None:
        return text(item.get("adId"))

    def to_record(self, item: dict, pid: PlatformId, brand: Brand, country: str | None) -> dict:
        ad_id = self.item_id(item)
        if not ad_id:
            raise MapError("adId: missing")
        raw_format = text(item.get("format"))
        fmt = FORMATS.get((raw_format or "").upper())
        if fmt is None:
            raise MapError("format: missing" if not raw_format else "format: unknown value")
        advertiser_url = text(item.get("advertiserUrl")) or ""
        member = "/in/" in advertiser_url
        company = _COMPANY.search(advertiser_url)
        if company and pid.id.isdigit() and company.group(1) != pid.id:
            raise MapError("advertiserUrl: an ad of another company than the one requested")
        ctas = item.get("ctas")
        status = text(item.get("adStatus"))
        variant = {
            "body": text(item.get("body")),
            "headline": text(item.get("headline")),
            "cta_text": text(ctas[0]) if isinstance(ctas, list) and ctas else text(ctas),
            "destination_url": http_url(item.get("clickUrl")),
            "sender": text(first(item.get("sender"), item.get("senderName"))) if fmt == "message" else None,
            "assets": _assets(item, fmt),
        }
        return {
            "platform": "linkedin",
            "library_id": ad_id,
            "advertiser": {"name": text(item.get("advertiserName")) or brand.name, "platform_id": pid.id,
                           "kind": "member" if member else pid.kind},
            "library_url": http_url(item.get("adLibraryUrl")) or f"{LIBRARY_DETAIL}{ad_id}",
            "format": fmt,
            "regions": [country] if country else [],
            "first_seen": parse_date(item.get("firstShownAt")),
            "last_seen": parse_date(item.get("lastShownAt")),
            "still_active": None if status is None else status.upper() == "ACTIVE",
            "paid_by": text(item.get("paidBy")),
            "flags": {
                "thought_leader": member or item.get("isThoughtLeader") is True,
                "lead_form": item.get("leadGenForm") is True or item.get("isLeadGenForm") is True,
            },
            "variants": [variant],
            "_unmapped": unmapped(item, _MAPPED),
        }


def library_url(pid: PlatformId) -> str:
    """Where a person can check this ID by eye."""
    if pid.id.isdigit():
        return f"{LIBRARY_SEARCH}?companyIds={pid.id}"
    return f"https://www.linkedin.com/company/{pid.id}/  (then open its ad library page to find the numeric ID)"
