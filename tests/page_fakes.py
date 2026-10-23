"""A fake PageFetcher and fictional landing-page HTML. Nothing here touches the network."""

from __future__ import annotations

from pathlib import Path

from adsaudit.pages.fetch import FetchResult

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pages"


def fixture_html(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def simple_html(h1: str, *paragraphs: str, ctas: tuple[str, ...] = ("Book a demo",)) -> str:
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    buttons = "".join(f'<a class="btn" href="/go">{c}</a>' for c in ctas)
    return (f"<html><head><title>{h1}</title></head><body><main><h1>{h1}</h1>{body}{buttons}"
            "<p>Built for revenue teams that want clean, verified contact data every single day.</p></main></body></html>")


class FakeFetcher:
    """url -> HTML string (served as an ok page) or a FetchResult. Unknown URLs get `default`
    (a generic ok page unless set). Records every fetched URL."""

    name = "fake"

    def __init__(self, pages: dict | None = None, default: str | FetchResult | None = None):
        self.pages = dict(pages or {})
        self.default = default if default is not None else simple_html(
            "Verified contact data", "Acme Data finds work emails and direct dials for your team."
        )
        self.calls: list[str] = []

    def fetch(self, url: str) -> FetchResult:
        self.calls.append(url)
        value = self.pages.get(url, self.default)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, FetchResult):
            return value
        return FetchResult("ok", url, 200, (), value)
