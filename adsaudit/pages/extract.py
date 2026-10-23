"""Landing-page blocks from raw HTML (spec 3.3). Pure functions, standard library only
(`html.parser`): no browser, no layout, no JavaScript.

`extract_page(html)` returns PageBlocks:

- `title`: the <title> text. `h1`: the first <h1>'s text.
- `lines`: the visible text as lines, in document order: text outside <script>, <style>,
  <noscript>, <template>, <svg>, <head>, elements marked `hidden`, `aria-hidden="true"` or an
  inline `display:none`, and outside <nav>, <footer> and role=navigation (menus and footers are
  noise for matching). A block-level tag or <br> ends a line; whitespace is collapsed; a line
  repeating the one before is dropped. Stored capped (MAX_LINES lines of MAX_LINE_CHARS).
- `hero_text`: APPROXIMATION. The spec's hero is the content above the first-screen boundary of
  the rendered layout, which needs a browser. Without one, the hero is the first HERO_WORDS
  words of the lines that follow the first <h1> up to the next <h2>/<h3> (inside <main> when
  the page has one), or the first HERO_WORDS words of the main/body lines when there is no <h1>. On most landing pages
  that is the sub-headline and the buttons beside it; on pages whose <h1> sits low or whose
  hero is an image it is wrong. A rendering fetcher should replace it.
- `ctas`: link, button and submit texts that start with an action verb (CTA_VERBS) or name a
  demo/trial, at most CTA_MAX_WORDS words; "log in"/"sign in" style links are not CTAs.
  Case-insensitive dedup, in document order, capped at MAX_CTAS.
- `forms`: one entry per <form> with at least one field: {"fields": n} counting inputs (not
  hidden, submit, button, image or reset), selects and textareas; site-search forms are left
  out. Plus one {"fields": "unknown", "provider": name} per embedded third-party form found by
  script/iframe markers (FORM_EMBEDS), whose fields only exist after JavaScript runs.
- `proof_blocks`: [{"kind", "text"}], at most MAX_PROOF_PER_KIND per kind and MAX_PROOF in all,
  from simple heuristics: `stat` (a short line with a statistic, see
  adsaudit.elements.facts.extract_stats; price lines don't count), `logos` (a
  "trusted by"/"used by" line, or LOGO_STRIP_MIN+ images that look like logos), `testimonial`
  (a <blockquote> or an element whose class/id says testimonial, quote or review, 8+ words),
  `rating` (review-site badge images or "4.8/5"-style lines).
- `pricing_present`: a price with a billing period ("$49/mo", "per user per month", "billed
  annually"), or a "pricing"/"plans" heading on a page that shows a money amount.
- `tags_found`: tracking tags by script/iframe/img source or inline code signatures
  (TAG_SIGNATURES): linkedin_insight, meta_pixel, google_tag, google_tag_manager,
  openai_pixel. Tags a tag manager injects at runtime are invisible here. The openai_pixel
  signature is provisional (any script/pixel from an OpenAI-owned host, or inline code naming
  an OpenAI pixel) until checked against a real install.
- `content_hash`: SHA-256 of the title, h1 and every visible line (uncapped) joined by
  newlines, so it changes when the readable page changes and not when scripts, nonces or
  markup do.

`classify(blocks, ...)` refines an HTTP-ok page: `blocked` for a bot challenge, `gated` for a
login wall, `error` when there is no readable text (a JavaScript-only page needs a rendering
fetcher), else `ok`.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import urlsplit

from adsaudit.elements.facts import extract_stats

MAX_LINES = 400
MAX_LINE_CHARS = 300
HERO_WORDS = 40
MAX_CTAS = 8
CTA_MAX_WORDS = 6
MAX_PROOF = 6
MAX_PROOF_PER_KIND = 2
MAX_PROOF_CHARS = 160
LOGO_STRIP_MIN = 4
MAX_INLINE_SCRIPT_CHARS = 300_000
MIN_READABLE_WORDS = 15
MAX_DEPTH = 512  # open elements tracked; keeps unclosed-tag soup linear
MAX_QUOTES = 50

_SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "head", "iframe", "object", "canvas", "select"}
_ZONE_TAGS = {"nav", "footer"}
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_BLOCK = {
    "address", "article", "aside", "blockquote", "br", "button", "dd", "details", "dialog", "div", "dl", "dt",
    "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr",
    "li", "main", "nav", "ol", "option", "p", "pre", "section", "summary", "table", "td", "th", "tr", "ul",
    "label", "select", "textarea", "title",
}
_NOT_FIELDS = {"hidden", "submit", "button", "image", "reset"}
_SEARCH_NAMES = {"q", "s", "search", "query", "keyword", "keywords"}
_WS = re.compile(r"\s+")
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.I)
_TESTIMONIAL_ATTR = re.compile(r"(?<![a-z])(testimonial|quote|review)", re.I)

CTA_VERBS = frozenset({
    "get", "start", "book", "request", "schedule", "try", "sign", "download", "contact", "talk", "buy",
    "subscribe", "join", "register", "see", "watch", "explore", "claim", "access", "apply", "chat", "call",
    "find", "discover", "compare", "read", "learn", "shop", "order", "upgrade", "create", "build", "reserve",
    "save", "unlock", "grab", "speak", "meet", "view", "check", "launch", "begin", "connect", "install",
})
_CTA_ANYWHERE = re.compile(r"\b(demo|free trial|trial)\b", re.I)
_NOT_CTA = re.compile(r"^(log ?in|sign ?in|login|signin|my account|sign out|log out)\b", re.I)

FORM_EMBEDS: dict[str, tuple[str, ...]] = {
    "hubspot": ("js.hsforms.net", "forms.hsforms.com", "hbspt.forms.create", "share.hsforms.com"),
    "marketo": ("/js/forms2/", "mktoform", "mktoforms2"),
    "pardot": ("pardot.com/l/", "go.pardot.com", "pi.pardot.com"),
    "typeform": ("embed.typeform.com", "form.typeform.com"),
}

TAG_SIGNATURES: dict[str, tuple[str, ...]] = {
    "linkedin_insight": ("snap.licdn.com/li.lms-analytics", "_linkedin_partner_id", "px.ads.linkedin.com"),
    "meta_pixel": ("fbevents.js", "fbq(", "facebook.com/tr?", "facebook.com/tr/"),
    "google_tag": ("googletagmanager.com/gtag/js", "gtag("),
    "google_tag_manager": ("googletagmanager.com/gtm.js", "googletagmanager.com/ns.html"),
    "openai_pixel": ("openai pixel", "openaipixel", "openai-pixel", "oaiq("),
}
_OPENAI_HOSTS = ("openai.com", "chatgpt.com", "oaistatic.com")

_TRUSTED = re.compile(
    r"\b(trusted by|used by|loved by|relied on by|chosen by|customers include|join(?:ing)? (?:over |more than )?"
    r"[\d,.]+\+?k?\s*(?:companies|teams|customers|businesses|users|brands))", re.I,
)
_RATING_LINE = re.compile(r"\b[1-5](?:\.\d)?\s*(?:/|out of)\s*5\b|★{3,}", re.I)
_REVIEW_SITES = re.compile(r"\b(g2|capterra|trustradius|gartner|getapp|software ?advice)\b|g2crowd|g2\.com", re.I)
_BADGE = re.compile(r"badge|award|leader|rating|review|stars?", re.I)
_PRICE_PERIOD = re.compile(
    r"[$€£]\s?\d[\d,.]*\s*(?:k\b)?\s*(?:/|per\s+)\s*(?:mo|month|yr|year|user|seat|license)\b"
    r"|\bper\s+(?:user|seat)\s+per\s+(?:month|year)\b|\bbilled\s+(?:annually|monthly|yearly)\b",
    re.I,
)
_PRICING_HEADING = re.compile(r"\b(pricing|plans|price)\b", re.I)
_MONEY = re.compile(r"[$€£]\s?\d")

_CHALLENGE = re.compile(
    r"just a moment|attention required|verify you are (?:a )?human|are you a robot|checking your browser|"
    r"captcha|access denied|request blocked|enable javascript and cookies to continue|ddos protection",
    re.I,
)
_LOGIN_PATH = re.compile(r"/(log-?in|sign-?in|sso|auth|account/login|users/sign_in)(/|$)", re.I)


@dataclass(frozen=True)
class PageBlocks:
    title: str | None = None
    h1: str | None = None
    hero_text: str | None = None
    ctas: tuple[str, ...] = ()
    forms: tuple[dict, ...] = ()
    proof_blocks: tuple[dict, ...] = ()
    pricing_present: bool = False
    tags_found: tuple[str, ...] = ()
    lines: tuple[str, ...] = ()  # capped for storage
    content_hash: str | None = None
    word_count: int = 0
    has_password: bool = False


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip()


@dataclass
class _Frame:
    tag: str
    skip: bool = False
    zone: bool = False
    footer: bool = False
    main: bool = False
    capture: str | None = None  # "a" | "button" | "h1" | "title" | "quote"
    attrs: dict = field(default_factory=dict)


@dataclass
class _Line:
    text: str
    main: bool
    hero: bool  # after the first <h1> and before the next <h2>/<h3>


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[_Frame] = []
        self.skip = self.zone = self.main = self.footer = 0
        self.buf: list[str] = []
        self.lines: list[_Line] = []
        self.title_parts: list[str] = []
        self.h1: str | None = None
        self.seen_h1 = False
        self.past_hero = False
        self.has_main = False
        self.captures: dict[int, tuple[_Frame, list[str]]] = {}  # id(frame) -> (open capturing frame, text parts)
        self.clickables: list[tuple[str, str]] = []  # (kind, text)
        self.quotes: list[str] = []
        self.forms: list[dict] = []
        self.form_depth = 0
        self.loose_fields = 0
        self.has_password = False
        self.sources: list[str] = []  # script/iframe/img/link URLs, for tags and embeds
        self.images: list[str] = []  # alt + src + class, lowercased, for logos and badges
        self.inline: list[str] = []
        self.inline_chars = 0
        self.headings: list[str] = []
        self.in_script = False

    # -- structure ---------------------------------------------------------------------------

    def _flush(self) -> None:
        text = _norm("".join(self.buf))
        self.buf = []
        if text and not self.skip and not self.zone:
            if not self.lines or self.lines[-1].text != text:
                self.lines.append(_Line(text, self.main > 0, self.seen_h1 and not self.past_hero))

    def handle_starttag(self, tag: str, attrs_list) -> None:
        attrs = {k: (v or "") for k, v in attrs_list}
        if tag in ("script", "iframe", "img", "source", "embed"):
            src = attrs.get("src") or attrs.get("data-src") or ""
            if src:
                self.sources.append(src.lower())
        if tag == "script":
            self.in_script = True
        if tag == "img":
            self.images.append(" ".join((attrs.get("alt", ""), attrs.get("src", ""), attrs.get("class", ""))).lower())
        if tag == "link" and attrs.get("href"):
            self.sources.append(attrs["href"].lower())
        if tag == "body":
            while any(f.tag == "head" for f in self.stack):
                self.handle_endtag("head")  # a page that never closes <head>
        if tag in _BLOCK:
            self._flush()
        if tag in ("input", "select", "textarea"):
            self._field(tag, attrs)
        if tag in _VOID or len(self.stack) >= MAX_DEPTH:
            return  # past MAX_DEPTH open elements (broken or hostile markup) structure stops being tracked

        hidden = ("hidden" in attrs or attrs.get("aria-hidden", "").lower() == "true"
                  or bool(_HIDDEN_STYLE.search(attrs.get("style", ""))))
        role = attrs.get("role", "").lower()
        frame = _Frame(tag, skip=tag in _SKIP_TAGS or hidden, zone=tag in _ZONE_TAGS or role == "navigation",
                       main=tag == "main" or role == "main", footer=tag == "footer", attrs=attrs)
        if tag == "title":
            if not self.title_parts and not any(f.tag == "svg" for f in self.stack):
                frame.capture = "title"
        elif tag == "h1" and self.h1 is None:
            frame.capture = "h1"
        elif tag in ("a", "button") or role == "button":
            frame.capture = "button" if tag == "button" or role == "button" else "a"
        elif tag == "blockquote" or _TESTIMONIAL_ATTR.search(attrs.get("class", "") + " " + attrs.get("id", "")):
            frame.capture = "quote"
        elif tag in ("h2", "h3"):
            frame.capture = "heading"
            self.past_hero = self.past_hero or self.seen_h1
        if frame.capture:
            self.captures[id(frame)] = (frame, [])
        if tag == "form":
            self.forms.append({"fields": 0, "search_only": True})
            self.form_depth += 1
        self.skip += frame.skip
        self.zone += frame.zone
        self.main += frame.main
        self.footer += frame.footer
        self.has_main = self.has_main or frame.main
        self.stack.append(frame)

    def handle_startendtag(self, tag: str, attrs_list) -> None:
        depth = len(self.stack)
        self.handle_starttag(tag, attrs_list)
        if len(self.stack) > depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.in_script = False
        if tag in _BLOCK:
            self._flush()
        if not any(f.tag == tag for f in self.stack):
            return
        while self.stack:
            frame = self.stack.pop()
            self._close(frame)
            if frame.tag == tag:
                break

    def _close(self, frame: _Frame) -> None:
        if frame.tag in _BLOCK:
            self._flush()
        self.skip -= frame.skip
        self.zone -= frame.zone
        self.main -= frame.main
        self.footer -= frame.footer
        if frame.tag == "form":
            self.form_depth -= 1
        entry = self.captures.pop(id(frame), None)
        if entry is None:
            return
        parts = entry[1]
        text = _norm(" ".join(parts))
        if frame.capture == "title":
            self.title_parts.append(text)
        elif frame.capture == "h1" and text:
            self.h1 = text
            self.seen_h1 = True
        elif frame.capture in ("a", "button") and text and not self.footer and not self.skip:
            self.clickables.append((frame.capture, text))
        elif (frame.capture == "quote" and text and len(self.quotes) < MAX_QUOTES
              and not any(q in text for q in self.quotes)):
            self.quotes.append(text)  # an outer testimonial block that only wraps a recorded quote is skipped
        elif frame.capture == "heading" and text:
            self.headings.append(text)

    def _field(self, tag: str, attrs: dict) -> None:
        kind = attrs.get("type", "text").lower() if tag == "input" else tag
        if tag == "input" and kind in ("submit", "button") and attrs.get("value") and not self.skip:
            self.clickables.append(("button", _norm(attrs["value"])))
        if kind in _NOT_FIELDS:
            return
        if kind == "password":
            self.has_password = True
        is_search = kind == "search" or attrs.get("name", "").lower() in _SEARCH_NAMES
        if self.form_depth and self.forms:
            form = self.forms[-1]
            form["fields"] += 1
            form["search_only"] = form["search_only"] and is_search
        elif not is_search:
            self.loose_fields += 1

    def handle_data(self, data: str) -> None:
        if self.in_script:
            if self.inline_chars < MAX_INLINE_SCRIPT_CHARS:
                self.inline.append(data.lower())
                self.inline_chars += len(data)
            return
        for frame, parts in self.captures.values():
            if frame.capture == "title" or not self.skip:
                parts.append(data)
        if not self.skip:
            self.buf.append(data)

    def close(self) -> None:
        super().close()
        while self.stack:
            self._close(self.stack.pop())
        self._flush()


# --- blocks ----------------------------------------------------------------------------------


def _words(text: str) -> list[str]:
    return text.split()


def _hero(p: _Parser) -> str | None:
    pool = [ln for ln in p.lines if ln.main] if p.has_main else list(p.lines)
    if p.seen_h1:
        after = [ln for ln in pool if ln.hero]
        if after and after[0].text == p.h1:
            after = after[1:]
        pool = after
    words: list[str] = []
    for ln in pool:
        words += _words(ln.text)
        if len(words) >= HERO_WORDS:
            break
    return " ".join(words[:HERO_WORDS]) or None


def _is_cta(text: str) -> bool:
    words = text.split()
    if not words or len(words) > CTA_MAX_WORDS or _NOT_CTA.match(text):
        return False
    first = re.sub(r"[^\w]", "", words[0].lower())
    return first in CTA_VERBS or bool(_CTA_ANYWHERE.search(text))


def _ctas(p: _Parser) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for _, text in p.clickables:
        text = text.strip(" →›»>")
        key = text.casefold()
        if key in seen or not _is_cta(text):
            continue
        seen.add(key)
        out.append(text)
        if len(out) >= MAX_CTAS:
            break
    return tuple(out)


def _forms(p: _Parser, haystack: str) -> tuple[dict, ...]:
    forms = [{"fields": f["fields"]} for f in p.forms if f["fields"] and not f["search_only"]]
    if not forms and p.loose_fields:
        forms.append({"fields": p.loose_fields})
    for provider, markers in FORM_EMBEDS.items():
        if any(m in haystack for m in markers):
            forms.append({"fields": "unknown", "provider": provider})
    return tuple(forms)


def _cap(text: str, limit: int = MAX_PROOF_CHARS) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return (cut or text[:limit]) + "…"


def _proof(p: _Parser) -> tuple[dict, ...]:
    """Candidates by kind in a fixed order (stat, logos, testimonial, rating), at most
    MAX_PROOF_PER_KIND each and MAX_PROOF in all."""
    candidates: dict[str, list[str]] = {"stat": [], "logos": [], "testimonial": [], "rating": []}
    for ln in p.lines:
        short = len(_words(ln.text)) <= 25
        if short and len(_words(ln.text)) <= 20 and extract_stats(ln.text) and not _PRICE_PERIOD.search(ln.text):
            candidates["stat"].append(ln.text)
        if short and _TRUSTED.search(ln.text):
            candidates["logos"].append(ln.text)
        if short and _RATING_LINE.search(ln.text):
            candidates["rating"].append(ln.text)
    logos = [i for i in p.images if "logo" in i]
    if len(logos) >= LOGO_STRIP_MIN:
        candidates["logos"].append(f"{len(logos)} logo images")
    badges = [i for i in p.images if _REVIEW_SITES.search(i) and _BADGE.search(i)]
    if badges:
        candidates["rating"].insert(0, f"{len(badges)} review-site badge image{'s' if len(badges) > 1 else ''}")
    candidates["testimonial"] = [q for q in p.quotes if len(_words(q)) >= 8]

    out: list[dict] = []
    seen: set[str] = set()
    for kind, texts in candidates.items():
        taken = 0
        for text in texts:
            text = _cap(text)
            if text.casefold() in seen or taken >= MAX_PROOF_PER_KIND or len(out) >= MAX_PROOF:
                continue
            seen.add(text.casefold())
            out.append({"kind": kind, "text": text})
            taken += 1
    return tuple(out)


def _pricing(p: _Parser, text: str) -> bool:
    if _PRICE_PERIOD.search(text):
        return True
    headings = [p.h1 or "", *p.headings]
    return any(_PRICING_HEADING.search(h) for h in headings) and bool(_MONEY.search(text))


def _host_of(src: str) -> str:
    try:
        return (urlsplit(src if "//" in src else "//" + src).hostname or "").lower()
    except ValueError:
        return ""


def _tags(p: _Parser, haystack: str) -> tuple[str, ...]:
    found = [name for name, sigs in TAG_SIGNATURES.items() if any(s in haystack for s in sigs)]
    if "openai_pixel" not in found and any(
        _host_of(s) == h or _host_of(s).endswith("." + h) for s in p.sources for h in _OPENAI_HOSTS
    ):
        found.append("openai_pixel")
    return tuple(found)


def extract_page(html: str) -> PageBlocks:
    p = _Parser()
    try:
        p.feed(html)
        p.close()
    except AssertionError:  # html.parser gives up on some malformed markup: keep what it read
        p._flush()
    title = _norm(" ".join(p.title_parts)) or None
    lines = [ln.text for ln in p.lines]
    text = "\n".join(lines)
    haystack = "\n".join(p.sources) + "\n" + "".join(p.inline)
    digest = hashlib.sha256("\n".join([title or "", p.h1 or "", *lines]).encode("utf-8")).hexdigest()
    return PageBlocks(
        title=title,
        h1=p.h1,
        hero_text=_hero(p),
        ctas=_ctas(p),
        forms=_forms(p, haystack),
        proof_blocks=_proof(p),
        pricing_present=_pricing(p, text),
        tags_found=_tags(p, haystack),
        lines=tuple(ln[:MAX_LINE_CHARS] for ln in lines[:MAX_LINES]),
        content_hash=digest,
        word_count=len(text.split()),
        has_password=p.has_password,
    )


def classify(blocks: PageBlocks, final_url: str | None = None, requested_url: str | None = None) -> tuple[str, str | None]:
    """(status, reason) for a page that came back HTTP 200: blocked, gated, error or ok."""
    sample = " ".join([blocks.title or "", *blocks.lines[:20]])
    if _CHALLENGE.search(blocks.title or "") or (blocks.word_count < 150 and _CHALLENGE.search(sample)):
        return "blocked", "bot challenge page"
    if blocks.has_password and blocks.word_count < 250:
        return "gated", "login form"
    if final_url and requested_url:
        final_path, asked_path = urlsplit(final_url).path, urlsplit(requested_url).path
        if _LOGIN_PATH.search(final_path) and not _LOGIN_PATH.search(asked_path):
            return "gated", "redirected to a login page"
    if blocks.word_count < MIN_READABLE_WORDS:
        return "error", "no readable text without rendering (JavaScript-only page?)"
    return "ok", None
