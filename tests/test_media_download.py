"""adsaudit.imaging.download: SSRF guard, caps, sniffing, rate limit. The HTTP layer is faked."""

from __future__ import annotations

import socket

import pytest

from adsaudit.imaging.download import (
    MAX_BYTES,
    USER_AGENT,
    Downloader,
    DownloadError,
    host_of,
    sniff_image,
)
from tests.media_fakes import PUBLIC_IP, FakeClock, FakeResolver, FakeResponse, FakeTransport, image_bytes

HOST = "cdn.example.invalid"
PNG = image_bytes()


def make(routes=None, resolver=None, **kwargs):
    clock = FakeClock()
    transport = FakeTransport(routes)
    dl = Downloader(
        resolver=resolver or FakeResolver(), transport=transport, clock=clock, sleep=clock.sleep, **kwargs
    )
    return dl, transport, clock


def test_fetches_image_with_identifying_user_agent_from_pinned_ip():
    dl, transport, _ = make()
    transport.add_image(HOST, "/ads/a.png?x=1", PNG)
    assert dl.fetch(f"https://{HOST}/ads/a.png?x=1") == PNG
    req = transport.requests[0]
    assert req.ip == PUBLIC_IP and req.host == HOST and req.scheme == "https" and req.port == 443
    assert req.headers["User-Agent"] == USER_AGENT
    assert "adsaudit" in USER_AGENT
    assert transport.responses[0].closed


@pytest.mark.parametrize(
    "url",
    ["ftp://cdn.example.invalid/a.png", "file:///etc/passwd", "data:image/png;base64,AAAA", "//cdn.example.invalid/a",
     "https://user:pw@cdn.example.invalid/a.png", "https:///a.png"],
)
def test_refuses_bad_urls(url):
    dl, transport, _ = make()
    with pytest.raises(DownloadError) as e:
        dl.fetch(url)
    assert e.value.outcome == "marked_missing"
    assert not transport.requests


@pytest.mark.parametrize(
    "ips",
    [
        ["127.0.0.1"], ["10.1.2.3"], ["172.16.0.9"], ["192.168.1.1"], ["169.254.169.254"], ["0.0.0.0"],
        ["100.64.0.1"], ["::1"], ["fe80::1"], ["fc00::1"], ["::ffff:127.0.0.1"], ["::ffff:10.0.0.1"],
        ["224.0.0.1"], [PUBLIC_IP, "10.0.0.1"],  # one private answer is enough to refuse
    ],
)
def test_ssrf_guard_refuses_non_public_addresses(ips):
    dl, transport, _ = make(resolver=FakeResolver({HOST: ips}))
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png")
    assert e.value.outcome == "marked_missing"
    assert "non-public address" in str(e.value)
    assert not transport.requests


@pytest.mark.parametrize("literal", ["127.0.0.1", "[::1]", "169.254.169.254", "localhost"])
def test_ssrf_guard_refuses_literal_and_localhost(literal):
    resolver = FakeResolver({"localhost": ["127.0.0.1"], "127.0.0.1": ["127.0.0.1"], "::1": ["::1"],
                             "169.254.169.254": ["169.254.169.254"]})
    dl, transport, _ = make(resolver=resolver)
    with pytest.raises(DownloadError):
        dl.fetch(f"http://{literal}/latest/meta-data")
    assert not transport.requests


def test_dns_rebinding_name_resolving_private_is_refused_and_connection_is_pinned():
    # The name is resolved once; the connection goes to that checked IP, never re-resolved.
    resolver = FakeResolver({"rebind.example.invalid": ["10.0.0.7"], HOST: [PUBLIC_IP]})
    dl, transport, _ = make(resolver=resolver)
    with pytest.raises(DownloadError):
        dl.fetch("https://rebind.example.invalid/a.png")
    transport.add_image(HOST, "/a.png", PNG)
    dl.fetch(f"https://{HOST}/a.png")
    assert resolver.calls.count(HOST) == 1
    assert transport.requests[-1].ip == PUBLIC_IP


def test_redirect_to_private_address_is_refused():
    resolver = FakeResolver({"internal.example.invalid": ["192.168.0.10"]})
    routes = {(HOST, "/a.png"): lambda: FakeResponse(302, {"location": "http://internal.example.invalid/x.png"})}
    dl, transport, _ = make(routes, resolver)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png")
    assert "non-public address" in str(e.value)
    assert len(transport.requests) == 1


def test_follows_relative_redirect():
    routes = {(HOST, "/a.png"): lambda: FakeResponse(301, {"location": "/b.png"})}
    dl, transport, _ = make(routes)
    transport.add_image(HOST, "/b.png", PNG)
    assert dl.fetch(f"https://{HOST}/a.png") == PNG


def test_too_many_redirects():
    routes = {(HOST, "/a.png"): lambda: FakeResponse(302, {"location": "/a.png"})}
    dl, transport, _ = make(routes)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png")
    assert "redirect" in str(e.value)


def test_size_cap_by_content_length():
    routes = {(HOST, "/big.png"): lambda: FakeResponse(200, {"content-type": "image/png", "content-length": str(MAX_BYTES + 1)}, [PNG])}
    dl, transport, _ = make(routes)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/big.png")
    assert e.value.outcome == "marked_missing" and "larger than" in str(e.value)
    assert transport.responses[0].read_bytes == 0


def test_size_cap_while_streaming_without_content_length():
    chunk = b"\x89PNG\r\n\x1a\n" + b"\0" * (1024 * 1024)
    routes = {(HOST, "/big.png"): lambda: FakeResponse(200, {"content-type": "image/png"}, [chunk] * 40)}
    dl, transport, _ = make(routes, max_bytes=5 * 1024 * 1024)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/big.png")
    assert "larger than" in str(e.value)
    assert transport.responses[0].read_bytes <= 7 * 1024 * 1024  # stopped soon after the cap
    assert transport.responses[0].closed


def test_default_cap_is_20_mb():
    assert MAX_BYTES == 20 * 1024 * 1024


@pytest.mark.parametrize("ctype", ["text/html; charset=utf-8", "application/json", "image/svg+xml"])
def test_non_image_content_type_refused(ctype):
    routes = {(HOST, "/a"): lambda: FakeResponse(200, {"content-type": ctype}, [b"<html>"])}
    dl, _, _ = make(routes)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a")
    assert e.value.outcome == "marked_missing" and "not an image" in str(e.value)


def test_image_content_type_with_non_image_bytes_refused():
    routes = {(HOST, "/a.png"): lambda: FakeResponse(200, {"content-type": "image/png"}, [b"<html>hello</html>"])}
    dl, _, _ = make(routes)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png")
    assert "not an image" in str(e.value)


def test_octet_stream_with_image_bytes_accepted():
    routes = {(HOST, "/a"): lambda: FakeResponse(200, {"content-type": "application/octet-stream"}, [PNG])}
    dl, _, _ = make(routes)
    assert dl.fetch(f"https://{HOST}/a") == PNG


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP", "GIF"])
def test_sniff_accepts_input_formats(fmt):
    assert sniff_image(image_bytes(fmt=fmt)) == fmt


@pytest.mark.parametrize("data", [b"", b"<svg xmlns=", b"BM\0\0", b"RIFF\0\0\0\0WAVE", b"%PDF-1.7"])
def test_sniff_rejects_others(data):
    assert sniff_image(data) is None


@pytest.mark.parametrize(
    "status,outcome", [(404, "marked_missing"), (410, "marked_missing"), (403, "marked_missing"),
                       (429, "skipped"), (500, "skipped"), (503, "skipped")],
)
def test_http_errors(status, outcome):
    routes = {(HOST, "/a.png"): lambda: FakeResponse(status, {}, [b""])}
    dl, _, _ = make(routes)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png")
    assert e.value.outcome == outcome and str(status) in str(e.value)


def test_network_errors_are_transient_and_never_echo_the_url():
    secret = "token=s3cr3t"
    routes = {(HOST, f"/a.png?{secret}"): ConnectionError(f"pool failed for https://{HOST}/a.png?{secret}")}
    dl, _, _ = make(routes)
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png?{secret}")
    assert e.value.outcome == "skipped"
    assert HOST in str(e.value) and "s3cr3t" not in str(e.value) and "?" not in str(e.value)


def test_dns_failure_is_transient():
    dl, _, _ = make(resolver=FakeResolver({HOST: socket.gaierror(8, "nodename nor servname")}))
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/a.png")
    assert e.value.outcome == "skipped"


def test_total_timeout_while_streaming():
    clock_holder = {}

    def slow():
        def chunks():
            for _ in range(100):
                clock_holder["clock"].now += 1.0
                yield b"\x89PNG\r\n\x1a\n"
        r = FakeResponse(200, {"content-type": "image/png"})
        r.iter_chunks = lambda size: chunks()
        return r

    dl, transport, clock = make({(HOST, "/slow.png"): slow})
    clock_holder["clock"] = clock
    with pytest.raises(DownloadError) as e:
        dl.fetch(f"https://{HOST}/slow.png")
    assert e.value.outcome == "skipped" and "timed out" in str(e.value)


def test_rate_limit_one_request_per_second_per_host():
    dl, transport, clock = make()
    for path in ("/a.png", "/b.png", "/c.png"):
        transport.add_image(HOST, path, PNG)
    transport.add_image("other.example.invalid", "/a.png", PNG)
    dl.fetch(f"https://{HOST}/a.png")
    dl.fetch("https://other.example.invalid/a.png")  # a different host doesn't wait
    assert clock.sleeps == []
    dl.fetch(f"https://{HOST}/b.png")
    assert clock.sleeps == [pytest.approx(1.0)]
    clock.now += 5
    dl.fetch(f"https://{HOST}/c.png")  # enough time passed: no wait
    assert len(clock.sleeps) == 1


@pytest.mark.parametrize(
    "url,host",
    [("https://CDN.Example.invalid:8443/a.png?sig=abc#frag", "cdn.example.invalid"),
     ("not a url", "(unknown host)"), ("https://[::1]/x", "::1")],
)
def test_host_of_never_returns_path_or_query(url, host):
    assert host_of(url) == host


def test_real_transport_pins_ip_and_sends_host_header_over_loopback():
    """The urllib3 transport itself, against a local server (the SSRF guard is bypassed on purpose:
    the transport is called directly with the loopback IP)."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from adsaudit.imaging.download import Request, _urllib3_transport

    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen["host"], seen["path"], seen["ua"] = self.headers["Host"], self.path, self.headers["User-Agent"]
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.end_headers()
            self.wfile.write(PNG)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        req = Request("http", "127.0.0.1", port, HOST, "/a.png?x=1",
                      {"Host": f"{HOST}:{port}", "User-Agent": USER_AGENT}, timeout=5)
        resp = _urllib3_transport(req)
        try:
            body = b"".join(resp.iter_chunks(1024))
        finally:
            resp.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert body == PNG and resp.status == 200 and resp.headers["content-type"] == "image/png"
    assert seen == {"host": f"{HOST}:{port}", "path": "/a.png?x=1", "ua": USER_AGENT}
