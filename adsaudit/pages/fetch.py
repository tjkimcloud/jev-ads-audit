"""Fetch a landing page's HTML: the PageFetcher seam and the keyless HttpFetcher.

`PageFetcher.fetch(url)` returns a FetchResult and never raises for a network problem. A
fetcher only maps the HTTP outcome; the stage (`adsaudit.stages.pages`) refines an `ok` page
into blocked or gated by its content (`adsaudit.pages.extract.classify`).

HttpFetcher (provider `http`, no key, no rendering): one plain GET per hop through
`adsaudit.imaging.download.Downloader`, so it inherits the same guards as image downloads:

- http and https only, no credentials in the URL; every hop's host must resolve only to public
  addresses and the connection goes to the checked address (DNS rebinding can't slip through).
- At most one request per second per host, TIMEOUT_S per socket operation and for the body.
- Redirects are followed by hand, at most MAX_REDIRECTS, each hop checked; the chain is
  recorded as cleaned URLs (`adsaudit.urls.clean_url`, tracking parameters dropped).
- A browser-like User-Agent and Accept header, since many marketing sites refuse obvious bots.
- Only text/html or application/xhtml+xml (or no Content-Type). The body is read up to
  MAX_BYTES (5 MB); a longer page is cut there and parsed as far as it got (`truncated`).
- Charset from Content-Type, else a <meta charset> in the first 4 KB, else UTF-8; bad bytes
  are replaced.

Status mapping: 200 -> ok; 401, 403, 407, 429, 451 -> blocked; 404, 410 -> 404; anything else
(5xx, other 4xx, refused address, DNS or connection failure, too many redirects, not HTML) ->
error. `outcome` is the failures-table outcome for a non-ok page: "skipped" when a later run
may get past it (429, 5xx, timeouts, connection errors), else "marked_missing". Errors name the
host only, never the URL.

Region-specific pages (spec status `region-specific`) are not detected yet: that needs fetches
from several regions. TODO when a provider with geo routing (e.g. Firecrawl) lands.

`build_fetcher(ws)` picks the fetcher from `providers.pages`: `http` (or unset) -> HttpFetcher;
`firecrawl` -> HttpFetcher too, with a note, because the Firecrawl client isn't built yet (a
FIRECRAWL_API_KEY changes nothing for now). Any other value is a UserError.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urljoin

from adsaudit.config.schema import Workspace
from adsaudit.errors import UserError
from adsaudit.imaging.download import CHUNK, Downloader, DownloadError, Resolver, Response, Transport
from adsaudit.urls import clean_url

MAX_BYTES = 5 * 1024 * 1024
TIMEOUT_S = 20.0
MAX_REDIRECTS = 5
MIN_INTERVAL_S = 1.0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/129.0.0.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.8",
    "Accept-Encoding": "identity",
}
FIRECRAWL_ENV = "FIRECRAWL_API_KEY"

_REDIRECTS = {301, 302, 303, 307, 308}
_BLOCKED = {401, 403, 407, 429, 451}
_GONE = {404, 410}
_HTML_TYPES = {"text/html", "application/xhtml+xml", ""}
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_\-]+)""", re.I)


@dataclass(frozen=True)
class FetchResult:
    status: str  # ok | blocked | 404 | error (the stage may refine ok into blocked or gated)
    final_url: str | None = None  # cleaned URL of the last hop
    http_status: int | None = None
    redirects: tuple[str, ...] = ()  # cleaned URLs of the hops after the first, in order
    html: str | None = None  # only for ok
    truncated: bool = False
    error: str | None = None  # host-only message for a non-ok page
    outcome: str | None = None  # failures outcome for a non-ok page: marked_missing | skipped


class PageFetcher(Protocol):
    name: str  # provider name, recorded on each page row

    def fetch(self, url: str) -> FetchResult: ...


def _clean_hop(url: str) -> str:
    return clean_url(url) or "(unusable URL)"


def _charset(content_type: str, head: bytes) -> str:
    m = re.search(r"charset\s*=\s*[\"']?([A-Za-z0-9_\-]+)", content_type, re.I)
    if m:
        return m.group(1)
    m = _META_CHARSET.search(head[:4096])
    return m.group(1).decode("ascii") if m else "utf-8"


def decode_html(data: bytes, content_type: str = "") -> str:
    charset = _charset(content_type, data)
    try:
        return data.decode(charset, errors="replace")
    except LookupError:  # an unknown charset name
        return data.decode("utf-8", errors="replace")


class HttpFetcher:
    name = "http"

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        min_interval: float = MIN_INTERVAL_S,
        max_bytes: int = MAX_BYTES,
        timeout: float = TIMEOUT_S,
        max_redirects: int = MAX_REDIRECTS,
    ):
        self._dl = Downloader(
            resolver=resolver, transport=transport, clock=clock, sleep=sleep, min_interval=min_interval,
            max_bytes=max_bytes, timeout=timeout, max_redirects=max_redirects, headers=HEADERS,
        )
        self._clock = clock
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._max_redirects = max_redirects

    def fetch(self, url: str) -> FetchResult:
        chain: list[str] = []
        current = url
        host = "(unknown host)"
        try:
            for _ in range(self._max_redirects + 1):
                resp, host = self._dl.open(current)
                try:
                    if resp.status in _REDIRECTS:
                        location = resp.headers.get("location")
                        if not location:
                            return self._error(current, chain, resp.status, f"{host}: redirect without a location",
                                               "marked_missing")
                        current = urljoin(current, location.strip())
                        chain.append(_clean_hop(current))
                        continue
                    return self._result(resp, host, current, chain)
                finally:
                    resp.close()
        except DownloadError as e:
            return self._error(current, chain, None, str(e), e.outcome)
        return self._error(current, chain, None, f"{host}: more than {self._max_redirects} redirects",
                           "marked_missing")

    @staticmethod
    def _error(url: str, chain: list[str], http_status: int | None, error: str, outcome: str,
               status: str = "error") -> FetchResult:
        return FetchResult(status, _clean_hop(url), http_status, tuple(chain), None, False, error, outcome)

    def _result(self, resp: Response, host: str, url: str, chain: list[str]) -> FetchResult:
        code = resp.status
        if code in _BLOCKED:
            return self._error(url, chain, code, f"{host}: HTTP {code}", "skipped" if code == 429 else "marked_missing",
                               status="blocked")
        if code in _GONE:
            return self._error(url, chain, code, f"{host}: HTTP {code}", "marked_missing", status="404")
        if code != 200:
            return self._error(url, chain, code, f"{host}: HTTP {code}", "skipped" if code >= 500 else "marked_missing")
        content_type = resp.headers.get("content-type") or ""
        ctype = content_type.split(";", 1)[0].strip().lower()
        if ctype not in _HTML_TYPES:
            return self._error(url, chain, code, f"{host}: not an HTML page (content-type {ctype[:60]})",
                               "marked_missing")
        start = self._clock()
        buf = bytearray()
        truncated = False
        try:
            for chunk in resp.iter_chunks(CHUNK):
                buf += chunk
                if len(buf) >= self._max_bytes:
                    truncated = len(buf) > self._max_bytes
                    del buf[self._max_bytes:]
                    break
                if self._clock() - start > self._timeout:
                    return self._error(url, chain, code, f"{host}: timed out after {self._timeout:g} s", "skipped")
        except Exception as e:  # noqa: BLE001 - urllib3 messages embed the URL: never pass them on
            return self._error(url, chain, code, f"{host}: download failed ({type(e).__name__})", "skipped")
        html = decode_html(bytes(buf), content_type)
        return FetchResult("ok", _clean_hop(url), code, tuple(chain), html, truncated)


def build_fetcher(ws: Workspace, env: Mapping[str, str] | None = None) -> tuple[PageFetcher, str | None]:
    """(fetcher, note) for `providers.pages`; the note says when the configured provider was
    replaced by the keyless HTTP fetcher."""
    env = os.environ if env is None else env
    provider = (ws.providers.get("pages") or "http").strip().lower()
    if provider == "http":
        return HttpFetcher(), None
    if provider == "firecrawl":
        why = ("the Firecrawl client isn't built yet" if env.get(FIRECRAWL_ENV)
               else f"no {FIRECRAWL_ENV} is set")
        return HttpFetcher(), (f"providers.pages is firecrawl but {why}: using the keyless http fetcher "
                               "(no rendering, no screenshot; JavaScript-only pages come back empty)")
    raise UserError(f"providers.pages: unknown provider {provider!r}; use http or firecrawl")
