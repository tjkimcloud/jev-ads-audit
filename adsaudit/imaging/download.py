"""Polite, guarded HTTP download of ad images.

`Downloader.fetch(url)` returns the image bytes or raises DownloadError. Rules:

- http and https only; no credentials in the URL.
- SSRF guard: the host is resolved once and every address it resolves to must be public
  (`ipaddress.is_global`, IPv4-mapped IPv6 unwrapped, multicast refused). The connection then goes
  to that checked IP (TLS still verifies the certificate for the host name), so a name that
  re-resolves to a private address between check and connect (DNS rebinding) can't slip through.
  Redirects (at most MAX_REDIRECTS) are followed by hand, each hop checked the same way.
- At most MAX_BYTES (20 MB), checked against Content-Length and again while streaming.
- TIMEOUT_S (20 s) per socket operation and for the whole download.
- Content-Type must be an image type, octet-stream or absent, and the bytes must start like a
  PNG, JPEG, WebP or GIF (sniff_image).
- At most one request per second per host (MIN_INTERVAL_S), across the Downloader's lifetime.
- Errors never include the URL: only the host (host_of), because query strings often carry
  signatures or tokens. DownloadError.outcome is "marked_missing" when the asset has no usable
  image (4xx, not an image, too large, refused address) and "skipped" for a transient problem
  (timeout, connection error, DNS failure, 429, 5xx) that a later run may get past.

The HTTP layer (`transport`) and DNS (`resolver`) are injectable so tests never touch the network.
`headers` replaces the default request headers (User-Agent, Accept, Accept-Encoding), and
`open(url)` makes one guarded request without following redirects: the landing-page fetcher
(`adsaudit.pages.fetch`) reuses both with its own headers and redirect handling.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from adsaudit import __version__

MAX_BYTES = 20 * 1024 * 1024
TIMEOUT_S = 20.0
MIN_INTERVAL_S = 1.0
MAX_REDIRECTS = 3
CHUNK = 64 * 1024
USER_AGENT = f"adsaudit/{__version__} (ad research tool; fetches public ad images once, 1 request/s per host)"

_REDIRECTS = {301, 302, 303, 307, 308}
_OK_TYPES = {"application/octet-stream", "binary/octet-stream", ""}
_DEFAULT_PORTS = {"http": 80, "https": 443}


class DownloadError(Exception):
    def __init__(self, message: str, outcome: str):
        super().__init__(message)
        self.outcome = outcome  # "marked_missing" or "skipped" (the failures table's outcomes)


class Response(Protocol):
    status: int
    headers: Mapping[str, str]  # case-insensitive lookup by lowercase name is enough

    def iter_chunks(self, size: int) -> Iterator[bytes]: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class Request:
    scheme: str
    ip: str  # the checked address to connect to
    port: int
    host: str  # for the Host header, SNI and certificate checks
    target: str  # path plus query, as sent on the request line
    headers: dict[str, str] = field(default_factory=dict)
    timeout: float = TIMEOUT_S


Resolver = Callable[[str, int], list[str]]
Transport = Callable[[Request], Response]


def host_of(url: str) -> str:
    """The URL's host name, lowercased, for logs. Never the path, query or credentials."""
    try:
        host = urlsplit(url).hostname
    except ValueError:
        host = None
    return host or "(unknown host)"


def sniff_image(data: bytes) -> str | None:
    """The image format the bytes start with (PNG, JPEG, WEBP, GIF), or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "GIF"
    return None


def _system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def _is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


class _Urllib3Response:
    def __init__(self, resp, pool):
        self._resp = resp
        self._pool = pool
        self.status = resp.status
        self.headers = {k.lower(): v for k, v in resp.headers.items()}

    def iter_chunks(self, size: int) -> Iterator[bytes]:
        return self._resp.stream(size)

    def close(self) -> None:
        self._resp.close()
        self._resp.release_conn()
        self._pool.close()  # one pool per request: it was made for this checked IP only


def _urllib3_transport(req: Request) -> Response:
    """Connect to req.ip, but speak HTTP (Host header) and TLS (SNI, certificate) as req.host."""
    import requests.certs
    import urllib3

    timeout = urllib3.Timeout(connect=req.timeout, read=req.timeout)
    common = {"port": req.port, "timeout": timeout, "retries": False, "maxsize": 1}
    if req.scheme == "https":
        pool = urllib3.HTTPSConnectionPool(
            req.ip, server_hostname=req.host, assert_hostname=req.host,
            cert_reqs="CERT_REQUIRED", ca_certs=requests.certs.where(), **common,
        )
    else:
        pool = urllib3.HTTPConnectionPool(req.ip, **common)
    try:
        resp = pool.urlopen(
            "GET", req.target, headers=req.headers, redirect=False, preload_content=False,
            decode_content=True, retries=False, assert_same_host=False,
        )
    except BaseException:
        pool.close()
        raise
    return _Urllib3Response(resp, pool)


class Downloader:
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
        headers: Mapping[str, str] | None = None,
    ):
        self._headers = dict(headers) if headers is not None else {
            "User-Agent": USER_AGENT, "Accept": "image/*", "Accept-Encoding": "identity",
        }
        self._resolve = resolver or _system_resolver
        self._transport = transport or _urllib3_transport
        self._clock = clock
        self._sleep = sleep
        self._min_interval = min_interval
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._max_redirects = max_redirects
        self._last_request: dict[str, float] = {}

    def fetch(self, url: str) -> bytes:
        for _ in range(self._max_redirects + 1):
            resp, host = self._open(url)
            try:
                if resp.status in _REDIRECTS:
                    location = resp.headers.get("location")
                    if not location:
                        raise DownloadError(f"{host}: redirect without a location", "marked_missing")
                    url = urljoin(url, location)
                    continue
                return self._read(resp, host)
            finally:
                resp.close()
        raise DownloadError(f"{host}: more than {self._max_redirects} redirects", "marked_missing")

    def open(self, url: str) -> tuple[Response, str]:
        """One guarded GET, no redirect following: (response, host). The caller closes the
        response. Raises DownloadError for a refused or failed request."""
        return self._open(url)

    def _open(self, url: str) -> tuple[Response, str]:
        try:
            parts = urlsplit(url)
            port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
            host = parts.hostname
        except ValueError:
            raise DownloadError(f"{host_of(url)}: malformed URL", "marked_missing") from None
        if parts.scheme not in _DEFAULT_PORTS:
            raise DownloadError(f"{host_of(url)}: only http and https URLs are fetched", "marked_missing")
        if not host:
            raise DownloadError("(unknown host): URL has no host", "marked_missing")
        if parts.username is not None or parts.password is not None:
            raise DownloadError(f"{host}: credentials in URLs are not allowed", "marked_missing")

        try:
            addresses = self._resolve(host, port)
        except (OSError, UnicodeError):
            raise DownloadError(f"{host}: DNS lookup failed", "skipped") from None
        if not addresses:
            raise DownloadError(f"{host}: DNS lookup returned no address", "skipped")
        if not all(_is_public(a) for a in addresses):
            raise DownloadError(f"{host}: resolves to a non-public address; refused", "marked_missing")

        target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        host_header = f"[{host}]" if ":" in host else host
        if port != _DEFAULT_PORTS[parts.scheme]:
            host_header += f":{port}"
        req = Request(
            scheme=parts.scheme, ip=addresses[0], port=port, host=host, target=target,
            headers={"Host": host_header, **self._headers},
            timeout=self._timeout,
        )
        self._wait_turn(host)
        try:
            return self._transport(req), host
        except DownloadError:
            raise
        except Exception as e:  # urllib3 messages embed the URL: never pass them on
            raise DownloadError(f"{host}: connection failed ({type(e).__name__})", "skipped") from None

    def _wait_turn(self, host: str) -> None:
        last = self._last_request.get(host)
        if last is not None:
            wait = self._min_interval - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()

    def _read(self, resp: Response, host: str) -> bytes:
        if resp.status in (429,) or resp.status >= 500:
            raise DownloadError(f"{host}: HTTP {resp.status}", "skipped")
        if resp.status != 200:
            raise DownloadError(f"{host}: HTTP {resp.status}", "marked_missing")
        ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if not (ctype.startswith("image/") or ctype in _OK_TYPES) or ctype == "image/svg+xml":
            raise DownloadError(f"{host}: not an image (content-type {ctype[:60]})", "marked_missing")
        length = resp.headers.get("content-length")
        if length and length.strip().isdigit() and int(length) > self._max_bytes:
            raise DownloadError(f"{host}: larger than {self._max_bytes // (1024 * 1024)} MB", "marked_missing")

        start = self._clock()
        buf = bytearray()
        try:
            for chunk in resp.iter_chunks(CHUNK):
                buf += chunk
                if len(buf) > self._max_bytes:
                    raise DownloadError(
                        f"{host}: larger than {self._max_bytes // (1024 * 1024)} MB", "marked_missing"
                    )
                if self._clock() - start > self._timeout:
                    raise DownloadError(f"{host}: timed out after {self._timeout:g} s", "skipped")
        except DownloadError:
            raise
        except Exception as e:
            raise DownloadError(f"{host}: download failed ({type(e).__name__})", "skipped") from None
        data = bytes(buf)
        if sniff_image(data) is None:
            raise DownloadError(f"{host}: not an image (unrecognised bytes)", "marked_missing")
        return data
