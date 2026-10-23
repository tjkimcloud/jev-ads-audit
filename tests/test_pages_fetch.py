"""HttpFetcher with DNS, HTTP and the clock faked: status mapping, redirects, SSRF and size guards."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from adsaudit.errors import UserError
from adsaudit.pages.fetch import HEADERS, HttpFetcher, build_fetcher
from tests.media_fakes import FakeClock, FakeResolver, FakeResponse, FakeTransport

HTML = b"<html><head><title>Acme</title></head><body><h1>Verified data</h1></body></html>"


def html_response(body=HTML, status=200, ctype="text/html; charset=utf-8", **headers):
    return lambda: FakeResponse(status, {"content-type": ctype, **headers}, [body])


def redirect(location, status=302):
    return lambda: FakeResponse(status, {"location": location}, [b""])


def make(routes=None, resolver=None, **kw):
    transport = FakeTransport(routes or {})
    clock = FakeClock()
    fetcher = HttpFetcher(resolver=resolver or FakeResolver(), transport=transport, clock=clock, sleep=clock.sleep, **kw)
    return fetcher, transport


def test_ok_page_with_browser_like_headers():
    fetcher, transport = make({("acme-data.example", "/product"): html_response()})
    result = fetcher.fetch("https://acme-data.example/product")
    assert result.status == "ok" and result.http_status == 200
    assert result.html.startswith("<html>") and result.final_url == "https://acme-data.example/product"
    sent = transport.requests[0].headers
    assert sent["User-Agent"] == HEADERS["User-Agent"] and sent["User-Agent"].startswith("Mozilla/5.0")
    assert "text/html" in sent["Accept"] and sent["Host"] == "acme-data.example"


def test_redirect_chain_is_recorded_cleaned():
    fetcher, _ = make({
        ("acme-data.example", "/go"): redirect("https://www.acme-data.example/product?utm_source=x&plan=pro"),
        ("www.acme-data.example", "/product?utm_source=x&plan=pro"): redirect("/product/email", 301),
        ("www.acme-data.example", "/product/email"): html_response(),
    })
    result = fetcher.fetch("https://acme-data.example/go")
    assert result.status == "ok"
    assert result.redirects == ("https://www.acme-data.example/product?plan=pro",
                                "https://www.acme-data.example/product/email")
    assert result.final_url == "https://www.acme-data.example/product/email"


def test_every_redirect_hop_is_ssrf_checked():
    resolver = FakeResolver({"internal.globex.example": ["10.0.0.5"]})
    fetcher, transport = make({("globex-leads.example", "/"): redirect("http://internal.globex.example/admin?k=secret")},
                              resolver=resolver)
    result = fetcher.fetch("https://globex-leads.example/")
    assert result.status == "error" and result.outcome == "marked_missing"
    assert "non-public" in result.error and "secret" not in result.error and "/admin" not in result.error
    assert [r.host for r in transport.requests] == ["globex-leads.example"]  # never connected to the private host


def test_loopback_and_non_http_are_refused():
    fetcher, transport = make(resolver=FakeResolver({"localhost": ["127.0.0.1"]}))
    assert fetcher.fetch("http://localhost/").status == "error"
    assert fetcher.fetch("file:///etc/passwd").status == "error"
    assert fetcher.fetch("https://user:pw@acme-data.example/").status == "error"
    assert transport.requests == []


def test_too_many_redirects():
    routes = {("acme-data.example", f"/r{i}"): redirect(f"/r{i + 1}") for i in range(10)}
    fetcher, transport = make(routes, max_redirects=3)
    result = fetcher.fetch("https://acme-data.example/r0")
    assert result.status == "error" and "more than 3 redirects" in result.error
    assert len(transport.requests) == 4


@pytest.mark.parametrize("code, status, outcome", [
    (403, "blocked", "marked_missing"),
    (401, "blocked", "marked_missing"),
    (429, "blocked", "skipped"),
    (404, "404", "marked_missing"),
    (410, "404", "marked_missing"),
    (500, "error", "skipped"),
    (400, "error", "marked_missing"),
])
def test_status_mapping(code, status, outcome):
    fetcher, _ = make({("initech-intel.example", "/p?token=abc"): html_response(status=code)})
    result = fetcher.fetch("https://initech-intel.example/p?token=abc")
    assert (result.status, result.outcome, result.http_status) == (status, outcome, code)
    assert result.html is None and "token" not in result.error and result.error.startswith("initech-intel.example")


def test_non_html_is_an_error():
    fetcher, _ = make({("acme-data.example", "/guide.pdf"): html_response(b"%PDF-1.7", ctype="application/pdf")})
    result = fetcher.fetch("https://acme-data.example/guide.pdf")
    assert result.status == "error" and "not an HTML page" in result.error


def test_missing_content_type_is_accepted():
    fetcher, _ = make({("acme-data.example", "/"): lambda: FakeResponse(200, {}, [HTML])})
    assert fetcher.fetch("https://acme-data.example/").status == "ok"


def test_body_is_cut_at_max_bytes():
    chunks = [b"<html><body><p>" + b"a" * 1000] * 10
    fetcher, transport = make({("acme-data.example", "/big"): lambda: FakeResponse(200, {"content-type": "text/html"}, chunks)},
                              max_bytes=2500)
    result = fetcher.fetch("https://acme-data.example/big")
    assert result.status == "ok" and result.truncated and len(result.html) == 2500
    assert transport.responses[0].read_bytes < 10 * 1015  # stopped reading early
    assert transport.responses[0].closed


def test_connection_error_names_the_host_only():
    fetcher, _ = make({("acme-data.example", "/x?sig=1"): ConnectionError("https://acme-data.example/x?sig=1 refused")})
    result = fetcher.fetch("https://acme-data.example/x?sig=1")
    assert result.status == "error" and result.outcome == "skipped" and "sig" not in result.error


def ws(pages=None):
    return SimpleNamespace(providers={} if pages is None else {"pages": pages})


def test_build_fetcher_picks_http_and_falls_back_from_firecrawl():
    fetcher, note = build_fetcher(ws("http"), env={})
    assert isinstance(fetcher, HttpFetcher) and note is None
    assert build_fetcher(ws(), env={})[1] is None
    fetcher, note = build_fetcher(ws("firecrawl"), env={})
    assert isinstance(fetcher, HttpFetcher) and "no FIRECRAWL_API_KEY" in note
    _, note = build_fetcher(ws("firecrawl"), env={"FIRECRAWL_API_KEY": "fake-not-real"})
    assert "isn't built yet" in note
    with pytest.raises(UserError, match="unknown provider"):
        build_fetcher(ws("scrapy"), env={})
