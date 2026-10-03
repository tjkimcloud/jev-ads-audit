"""Landing-page URL cleaning (spec 3.3). Pure string work: no network, no redirect following.

`clean_url` is the dedup key for landing pages, so many ads map to one page:
- only http(s); anything else, or anything unparseable, is None
- lowercase scheme and host; IDNA-encode the host and drop its trailing dot; drop credentials,
  the fragment and default ports
- treat both '&' and ';' as query separators (the result always uses '&')
- remove tracking parameters (TRACKING_PARAMS, any name starting with TRACKING_PREFIXES, and
  `ref` when its value is a known ad-platform tag), then sort the rest by name; repeated names
  keep their order
- strip the trailing slash on non-root paths; an empty path becomes "/"
- percent-encode spaces in the path and query

The tracking lists are module constants for now; spec 3.3 wants them configurable (workspace
config) later.

Kept parameters are copied byte for byte (never decoded and re-encoded), so cleaning a clean
URL returns it unchanged.
"""

from __future__ import annotations

import re
from urllib.parse import unquote_plus, urlsplit, urlunsplit

_QUERY_SEPARATORS = re.compile(r"[&;]")

# Compared case-insensitively. `trk` is deliberately absent: some sites use it for routing.
TRACKING_PARAMS = frozenset({
    "gclid", "gbraid", "wbraid", "dclid", "fbclid", "li_fat_id", "msclkid", "twclid", "ttclid",
    "mc_cid", "mc_eid", "_hsenc", "_hsmi", "hsctatracking", "__hstc", "__hssc", "__hsfp",
    "mkt_tok", "gad_source", "gad_campaignid", "_gl", "srsltid", "igshid", "s_kwcid", "ef_id", "_ga",
    "yclid", "wickedid",
})
TRACKING_PREFIXES = ("utm_", "hsa_")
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
    if ":" in host:  # IPv6 literal
        netloc = f"[{host}]"
    else:
        host = host.rstrip(".")
        if not host:
            return None
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            return None
        netloc = host
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc += f":{port}"

    path = parts.path.replace(" ", "%20") or "/"
    if len(path) > 1:
        path = path.rstrip("/") or "/"

    query = parts.query.replace(" ", "%20")
    pieces = [p for p in _QUERY_SEPARATORS.split(query) if p and not _is_tracking(p)]
    query = "&".join(sorted(pieces, key=_sort_key))
    return urlunsplit((scheme, netloc, path, query, ""))
