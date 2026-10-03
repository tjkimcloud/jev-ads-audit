"""Landing-page URL cleaning (spec 3.3). Pure string work: no network, no redirect following.

`clean_url` is the dedup key for landing pages, so many ads map to one page:
- only http(s); anything else, or anything unparseable, is None
- lowercase scheme and host; drop credentials, the fragment and default ports
- remove tracking parameters (TRACKING_PARAMS, any `utm_*`, and `ref` when its value is a
  known ad-platform tag), then sort the rest by name; repeated names keep their order
- strip the trailing slash on non-root paths; an empty path becomes "/"

Kept parameters are copied byte for byte (never decoded and re-encoded), so cleaning a clean
URL returns it unchanged.
"""

from __future__ import annotations

from urllib.parse import unquote_plus, urlsplit, urlunsplit

TRACKING_PARAMS = frozenset({
    "gclid", "gbraid", "wbraid", "dclid", "fbclid", "li_fat_id", "msclkid", "twclid", "ttclid",
    "mc_cid", "mc_eid", "_hsenc", "_hsmi", "hsctatracking", "__hstc", "__hssc", "__hsfp",
})
TRACKING_PREFIXES = ("utm_",)
# `ref` is often meaningful (referral codes, partner IDs); it's dropped only for these values.
REF_TRACKER_VALUES = frozenset({
    "linkedin", "facebook", "fb", "instagram", "ig", "meta", "google", "googleads", "adwords",
    "youtube", "bing", "chatgpt", "openai", "twitter", "x", "reddit", "ads", "ad", "paid", "cpc", "ppc",
})
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _is_tracking(piece: str) -> bool:
    raw_key, _, raw_value = piece.partition("=")
    key = unquote_plus(raw_key).strip().lower()
    if key in TRACKING_PARAMS or key.startswith(TRACKING_PREFIXES):
        return True
    return key == "ref" and unquote_plus(raw_value).strip().lower() in REF_TRACKER_VALUES


def _sort_key(piece: str) -> str:
    return unquote_plus(piece.partition("=")[0])


def clean_url(url: str | None) -> str | None:
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS:
            return None
        host = parts.hostname  # already lowercased by urllib
        port = parts.port  # raises ValueError when out of range or not a number
    except ValueError:
        return None
    if not host:
        return None

    netloc = f"[{host}]" if ":" in host else host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc += f":{port}"

    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"

    pieces = [p for p in parts.query.split("&") if p and not _is_tracking(p)]
    query = "&".join(sorted(pieces, key=_sort_key))
    return urlunsplit((scheme, netloc, path, query, ""))
