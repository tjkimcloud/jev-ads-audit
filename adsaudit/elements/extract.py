"""Per-format element extraction (spec 4.2): one creative unit in, eight element rows out.

Pure functions, no database. `adsaudit.stages.elements` loads units and stores the rows. The
payload shapes are documented in `adsaudit.elements` (the package docstring).

Format routing (`_route`):

| Route        | When                                                           |
|--------------|----------------------------------------------------------------|
| search       | format `search` (Google search)                                |
| youtube      | format `youtube`                                               |
| display      | format `display`                                               |
| card         | format `card` (ChatGPT)                                        |
| message      | format `message`                                               |
| document     | format `document`                                              |
| carousel     | format `carousel`                                              |
| headline_led | format `text` or `spotlight` (LinkedIn text/spotlight ads)     |
| vertical     | format `video`/`image` with sub_platform `reels`/`stories`, or a video with no sub_platform whose aspect ratio is below VERTICAL_MAX_RATIO |
| feed_video   | any other `video`                                              |
| feed         | everything else (`image`, `event`)                             |

Feed video vs Reels/Stories: a feed video's hook keeps the primary text up to the cutoff and the
transcript opening as separate fields (`text`, `transcript_opening`, plus `on_screen_text`); a
Reels/Stories hook leaves the primary text out (on-screen text and transcript opening only).
Logo assets are never used as "the first asset".
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from adsaudit.elements.facts import compute_facts, extract_stats
from adsaudit.elements.language import is_english
from adsaudit.judge.images import image_ref
from adsaudit.elements.text import (
    ends_sentence,
    first_line,
    opening_window,
    split_sentences,
    truncate_at_word,
)

ELEMENTS = ("hook", "body", "offer", "visual", "whole", "page", "match", "subject")

FALLBACK_CUTOFFS: dict[str, int] = {"linkedin": 150, "meta": 125}
"""Characters shown before "see more" when the library render doesn't expose the cutoff."""

MAX_CANDIDATES = 4
VERTICAL_MAX_RATIO = 0.7  # width / height; 9:16 is 0.5625, 4:5 feed video is 0.8
REELS_WINDOW_S = 3
YOUTUBE_WINDOW_S = 5
FEED_VIDEO_WINDOW_S = 3

# skipped_reason values
NON_ENGLISH = "non_english"
NO_VISION = "no_prepared_image"
NO_PAGE = "no_landing_page_fetched"
NO_DESTINATION = "no_destination_url"
NO_VISUAL_IN_FORMAT = "no_visual_in_format"
NO_VISUAL_ASSET = "no_visual_asset"
NO_AD_TEXT = "no_ad_text"
OWN_BRAND = "own_brand_ad"
NO_POSITIONING = "no_subject_positioning"
NO_PAGE_TEXT = "no_page_text"
PAGE_STATUS_PREFIX = "page_status_"  # + the page's status: blocked, gated, 404, error, none (lead form)

MAX_PAGE_CTAS = 6
MAX_PAGE_PROOF = 5
MAX_AD_STATS = 5
MAX_RELEVANT_LINES = 6
MAX_RELEVANT_CHARS = 200
MIN_LINE_OVERLAP = 2


@dataclass(frozen=True)
class AssetIn:
    kind: str
    position: int
    width: int | None = None
    height: int | None = None
    aspect_ratio: float | None = None
    duration_s: float | None = None
    transcript: str | None = None
    ocr_text: str | None = None
    card_headline: str | None = None
    card_destination_url: str | None = None
    sha256: str | None = None  # of the prepared image, set by the media stage
    path: str | None = None


@dataclass(frozen=True)
class PageIn:
    """The landing page linked to a unit (adsaudit.stages.pages). status "none" = lead-form ad."""

    status: str
    title: str | None = None
    h1: str | None = None
    hero_text: str | None = None
    ctas: tuple[str, ...] = ()
    forms: tuple[dict, ...] = ()
    proof_blocks: tuple[dict, ...] = ()
    pricing_present: bool = False
    lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class UnitIn:
    unit_id: str
    record_id: str
    variant_id: str
    platform: str
    sub_platform: str | None
    format: str
    brand: str
    is_subject_brand: bool
    is_lead_form: bool
    body: str | None
    headline: str | None
    description: str | None
    cta_text: str | None
    display_url: str | None
    destination_url: str | None
    primary_text_cutoff: int | None
    assets: tuple[AssetIn, ...]
    headlines: tuple[str, ...] = ()  # Google search headlines 1..n, when the source gives them as a list
    sender: str | None = None  # message ads
    page: PageIn | None = None  # the fetched landing page, when the pages stage linked one


@dataclass(frozen=True)
class Context:
    competitor_names: tuple[str, ...]  # every workspace brand name; the ad's own brand is excluded per unit
    subject_name: str
    positioning: str | None
    proof_points: tuple[str, ...] = ()
    cutoffs: dict[str, int] = field(default_factory=lambda: dict(FALLBACK_CUTOFFS))


@dataclass(frozen=True)
class Element:
    element: str
    payload: dict[str, Any] | None
    extraction_method: str | None
    candidates: dict[str, str] | None
    skipped_reason: str | None
    facts: dict[str, Any] | None = None  # code facts; stored beside the payload, never sent to Jev


@dataclass
class _Part:
    """An extracted hook/body/offer: fields, or the reason it is missing."""

    method: str
    fields: dict[str, Any] = field(default_factory=dict)
    missing: str | None = None
    candidates: dict[str, str] | None = None
    truncated: bool = False

    @property
    def present(self) -> bool:
        return self.missing is None


def _clean_fields(**kw: Any) -> dict[str, Any]:
    return {k: v for k, v in kw.items() if v not in (None, "", [], False)}


def _part(method: str, missing: str, **kw: Any) -> _Part:
    fields = _clean_fields(**kw)
    return _Part(method, fields) if fields else _Part(method, missing=missing)


# --- unit helpers ------------------------------------------------------------------------------


def _sorted_assets(u: UnitIn, *kinds: str) -> list[AssetIn]:
    """Assets of the given kinds (any kind but `logo` when none given), by position."""
    wanted = (lambda a: a.kind in kinds) if kinds else (lambda a: a.kind != "logo")
    return sorted((a for a in u.assets if wanted(a)), key=lambda a: a.position)


def _first(u: UnitIn, *kinds: str) -> AssetIn | None:
    found = _sorted_assets(u, *kinds)
    return found[0] if found else None


def _route(u: UnitIn) -> str:
    simple = {
        "search": "search", "youtube": "youtube", "display": "display", "card": "card", "message": "message",
        "document": "document", "carousel": "carousel", "text": "headline_led", "spotlight": "headline_led",
    }
    if u.format in simple:
        return simple[u.format]
    sub = (u.sub_platform or "").lower()
    if u.format in ("video", "image") and sub in ("reels", "stories"):
        return "vertical"
    if u.format == "video":
        video = _first(u, "video")
        if not sub and video is not None and video.aspect_ratio is not None and video.aspect_ratio < VERTICAL_MAX_RATIO:
            return "vertical"
        return "feed_video"
    return "feed"


def _visible_text(u: UnitIn, ctx: Context) -> tuple[str | None, bool]:
    if not u.body:
        return None, False
    cutoff = u.primary_text_cutoff if u.primary_text_cutoff is not None else ctx.cutoffs.get(u.platform)
    if cutoff is None:
        return u.body, False
    text, truncated = truncate_at_word(u.body, cutoff)
    return (text or None), truncated


def _candidates(text: str | None, truncated: bool) -> dict[str, str] | None:
    sentences = split_sentences(text)
    if truncated and sentences and not ends_sentence(sentences[-1]) and len(sentences) > 1:
        sentences = sentences[:-1]  # the fragment cut by "see more"
    if len(sentences) < 2:
        return None
    return {f"c{i}": s for i, s in enumerate(sentences[:MAX_CANDIDATES])}


def _search_parts(u: UnitIn) -> list[str]:
    """Search headlines 1..n: the list when the source gave one, else the "|"-joined headline split."""
    if u.headlines:
        return list(u.headlines)
    if not u.headline:
        return []
    return [p.strip() for p in u.headline.split("|") if p.strip()]


def _display_path(display_url: str | None) -> str | None:
    """The path of a search ad's display URL, without scheme, host, query or fragment."""
    if not display_url:
        return None
    parts = urlsplit(display_url if "://" in display_url else f"//{display_url}")
    return parts.path.strip("/") or None


def _display_cta_line(ocr: str | None, cta: str | None) -> str | None:
    """The render line holding the CTA text when it appears, else the render's last line."""
    lines = [line.strip() for line in (ocr or "").splitlines() if line.strip()]
    if not lines:
        return None
    if cta:
        for line in lines:
            if cta.casefold() in line.casefold():
                return line
    return lines[-1]


def _ocr(a: AssetIn | None) -> str | None:
    return a.ocr_text if a is not None else None


def _transcript(a: AssetIn | None) -> str | None:
    return a.transcript if a is not None else None


# --- hook / body / offer -----------------------------------------------------------------------


def _hook(u: UnitIn, ctx: Context, route: str) -> _Part:
    if route == "search":
        parts = _search_parts(u)
        return _part("search_headline_1", "no_headline", headline=parts[0] if parts else None)
    if route == "youtube":
        video = _first(u, "video")
        return _part("youtube_opening_5s", "no_transcript",
                     transcript_opening=opening_window(_transcript(video), YOUTUBE_WINDOW_S),
                     on_screen_text=_ocr(video))
    if route == "display":
        return _part("display_first_text_line", "no_render_text", largest_text=first_line(_ocr(_first(u))))
    if route == "card":
        return _part("card_title_and_image_text", "no_headline_or_image_text",
                     headline=u.headline, image_text=first_line(_ocr(_first(u, "image"))))
    if route == "message":
        return _part("message_first_line", "no_message_body", sender=u.sender, opening_line=first_line(u.body))
    if route == "document":
        return _part("document_cover", "no_cover_text", cover_text=_ocr(_first(u, "document_page")))
    if route == "headline_led":
        return _part("headline", "no_headline", headline=u.headline)
    if route == "vertical":
        visual = _first(u, "video") or _first(u)
        return _part("vertical_on_screen_and_opening", "no_on_screen_text_or_transcript",
                     on_screen_text=_ocr(visual),
                     transcript_opening=opening_window(_transcript(visual), REELS_WINDOW_S))

    text, truncated = _visible_text(u, ctx)
    if route == "carousel":
        card = _first(u, "carousel_card")
        part = _part("carousel_card_1_and_text", "no_primary_text_or_card_1", text=text,
                     card_headline=card.card_headline if card else None, image_text=first_line(_ocr(card)))
    elif route == "feed_video":
        video = _first(u, "video")
        part = _part("feed_video_text_and_opening", "no_primary_text_or_transcript", text=text,
                     on_screen_text=first_line(_ocr(video)),
                     transcript_opening=opening_window(_transcript(video), FEED_VIDEO_WINDOW_S))
    else:
        part = _part("feed_text_to_cutoff", "no_primary_text_or_image_text", text=text,
                     image_text=first_line(_ocr(_first(u, "image"))))
    if part.present:
        part.truncated = truncated
        part.candidates = _candidates(text, truncated)
    return part


def _body(u: UnitIn, route: str) -> _Part:
    if route == "search":
        return _part("search_description", "no_description", text=u.description)
    if route in ("headline_led", "card"):
        return _part("description", "no_description", text=u.description)
    if route == "youtube":
        return _part("transcript", "no_transcript", transcript=_transcript(_first(u, "video")))
    if route == "vertical":
        visual = _first(u, "video") or _first(u)
        return _part("transcript_and_primary_text", "no_transcript_or_primary_text",
                     transcript=_transcript(visual), text=u.body)
    if route == "display":
        ocr = _ocr(_first(u)) or ""
        rest = "\n".join(line.strip() for line in ocr.splitlines()[1:] if line.strip()) if ocr else None
        return _part("display_remaining_text", "no_remaining_render_text", text=rest)
    if route == "message":
        return _part("message_body", "no_message_body", text=u.body)
    return _part("primary_text", "no_body_text", text=u.body)


def _offer(u: UnitIn, route: str) -> _Part:
    lead_form = u.is_lead_form
    if route == "search":
        parts = _search_parts(u)
        return _part("search_headlines_2_3_and_path", "no_offer_text", headlines=parts[1:],
                     display_path=_display_path(u.display_url), cta=u.cta_text)
    if route in ("headline_led", "card", "message"):
        return _part(f"{route}_cta", "no_cta", cta=u.cta_text, lead_form=lead_form)
    if route == "display":
        return _part("display_cta_line", "no_render_text", cta=u.cta_text,
                     render_cta_line=_display_cta_line(_ocr(_first(u)), u.cta_text))
    if route == "carousel":
        cards = [c.card_headline for c in _sorted_assets(u, "carousel_card") if c.card_headline]
        return _part("headline_cta_and_card_headlines", "no_cta_or_headline", headline=u.headline,
                     cta=u.cta_text, card_headlines=cards, lead_form=lead_form)
    part = _part("headline_and_cta", "no_cta_or_headline", headline=u.headline, cta=u.cta_text, lead_form=lead_form)
    if part.present and set(part.fields) == {"lead_form"}:
        return _Part(part.method, missing="no_cta_or_headline")
    return part


# --- assembly ----------------------------------------------------------------------------------


def _all_text(u: UnitIn) -> str:
    texts = [u.body, u.headline, *u.headlines, u.description, u.cta_text]
    for a in u.assets:
        texts += [a.ocr_text, a.transcript, a.card_headline]
    return "\n".join(t for t in texts if t)


def _skipped(name: str, reason: str) -> Element:
    return Element(name, None, None, None, reason)


def _facts(part: _Part, competitors: list[str], *, hook: bool = False) -> dict[str, Any]:
    facts = compute_facts([v for v in part.fields.values() if isinstance(v, str)], competitors)
    if hook:
        facts["truncated"] = part.truncated
    return facts


def _from_part(name: str, part: _Part, facts: dict[str, Any] | None = None) -> Element:
    if not part.present:
        return _skipped(name, part.missing or NO_AD_TEXT)
    return Element(name, dict(part.fields), part.method, part.candidates, None, facts)


_VIDEO_FORMATS = {"video", "youtube"}


def _prepared_image(u: UnitIn) -> str | None:
    """The image reference of the unit's first non-logo asset with a prepared image, or None."""
    for a in u.assets:
        if a.kind != "logo" and a.path and a.sha256:
            return image_ref(a.sha256)
    return None


def _visual(u: UnitIn, route: str) -> Element:
    if route == "search":
        return _skipped("visual", NO_VISUAL_IN_FORMAT)
    if not [a for a in u.assets if a.kind != "logo"]:
        return _skipped("visual", NO_VISUAL_ASSET)
    ref = _prepared_image(u)
    if ref is None:
        return _skipped("visual", NO_VISION)  # the media stage hasn't prepared an image yet
    facts = {"is_video": u.format in _VIDEO_FORMATS}
    return Element("visual", {"image": ref}, "prepared_image", None, None, facts)


def _page_reason(u: UnitIn) -> str | None:
    """Why page and match are skipped, or None when the unit has a fetched page with status ok."""
    if u.page is not None:
        return None if u.page.status == "ok" else PAGE_STATUS_PREFIX + u.page.status
    has_link = u.destination_url or any(a.card_destination_url for a in u.assets)
    return NO_PAGE if has_link else NO_DESTINATION


def _form_text(form: dict) -> str:
    fields = form.get("fields")
    if fields == "unknown":
        return f"embedded {form.get('provider') or 'third-party'} form, fields unknown"
    return f"form with {fields} field{'' if fields == 1 else 's'}"


def _page(p: PageIn) -> Element:
    title = p.title if p.title and p.title != p.h1 else None
    fields = _clean_fields(
        title=title, h1=p.h1, hero=p.hero_text, ctas=list(p.ctas[:MAX_PAGE_CTAS]),
        forms=[_form_text(f) for f in p.forms],
        proof=[f"{b.get('kind')}: {b.get('text')}" for b in p.proof_blocks[:MAX_PAGE_PROOF]],
        pricing_shown=p.pricing_present,
    )
    if not fields:
        return _skipped("page", NO_PAGE_TEXT)
    return Element("page", fields, "page_blocks", None, None)


_TOKEN = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    "about above after again also because been before being both could does doing down each from further "
    "have having here into just more most other ours over same should some such than that their them then "
    "there these they this those through under until very were what when where which while will with would "
    "your yours".split()
)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", _fold(text))


def _content_words(text: str) -> set[str]:
    """Lowercase words of 4+ letters that aren't stopwords (a plural "s" dropped), plus numbers."""
    words = set()
    for w in _TOKEN.findall(_fold(text)):
        if w.isdigit():
            words.add(w)
        elif len(w) >= 4 and w not in _STOPWORDS:
            words.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return words


def _strings(fields: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for v in fields.values():
        if isinstance(v, str):
            out.append(v)
        elif isinstance(v, list):
            out += [x for x in v if isinstance(x, str)]
    return out


def _relevant_lines(p: PageIn, ad_text: str, stat_numbers: set[str]) -> list[str]:
    """Page lines sharing at least MIN_LINE_OVERLAP content words with the ad, or holding a number
    from an ad stat the page doesn't state verbatim; the best MAX_RELEVANT_LINES, in page order.
    Lines already sent as the page's h1 or hero are left out."""
    ad_words = _content_words(ad_text)
    shown = {_fold(x) for x in (p.h1, p.hero_text) if x}
    hero = _fold(p.hero_text or "")
    scored = []
    for i, line in enumerate(p.lines):
        folded = _fold(line)
        if folded in shown or folded in hero:
            continue
        score = len(_content_words(line) & ad_words)
        if stat_numbers & set(_TOKEN.findall(folded)):
            score += MIN_LINE_OVERLAP
        if score >= MIN_LINE_OVERLAP:
            scored.append((-score, i, line))
    best = sorted(scored)[:MAX_RELEVANT_LINES]
    return [truncate_at_word(line, MAX_RELEVANT_CHARS)[0] for _, _, line in sorted(best, key=lambda t: t[1])]


def _match(u: UnitIn, p: PageIn, hook: _Part, body: _Part, offer: _Part) -> Element:
    if not (hook.present or offer.present):
        return _skipped("match", NO_AD_TEXT)
    stats = [s["text"] for s in extract_stats(_all_text(u))]
    page_text = _squash("\n".join([p.title or "", p.h1 or "", p.hero_text or "", *p.lines]))
    exact = [s for s in stats if _squash(s) in page_text]
    unmatched = [s for s in stats if s not in exact]
    numbers = {t for s in unmatched for t in _TOKEN.findall(_fold(s)) if t.isdigit()}
    ad_text = "\n".join(t for part in (hook, body, offer) if part.present for t in _strings(part.fields))
    payload = _clean_fields(
        ad_promise=dict(hook.fields) if hook.present else None,
        ad_offer=dict(offer.fields) if offer.present else None,
        ad_stats=unmatched[:MAX_AD_STATS],
        page_h1=p.h1, page_hero=p.hero_text, page_ctas=list(p.ctas[:MAX_PAGE_CTAS]),
        relevant_lines=_relevant_lines(p, ad_text, numbers),
    )
    facts = {"ad_stats": stats, "ad_stats_exact_on_page": exact}
    return Element("match", payload, "ad_vs_page_blocks", None, None, facts)


def _subject(u: UnitIn, ctx: Context, hook: _Part, body: _Part) -> Element:
    if u.is_subject_brand:
        return _skipped("subject", OWN_BRAND)
    positioning = (ctx.positioning or "").strip()
    if not positioning:
        return _skipped("subject", NO_POSITIONING)
    ad = body if body.present else hook
    if not ad.present:
        return _skipped("subject", NO_AD_TEXT)
    subject = _clean_fields(name=ctx.subject_name, positioning=positioning, proof_points=list(ctx.proof_points))
    return Element("subject", {"ad": dict(ad.fields), "subject": subject}, "ad_body_and_subject", None, None)


def extract_unit(u: UnitIn, ctx: Context) -> list[Element]:
    """The unit's eight elements, in ELEMENTS order."""
    if not is_english(_all_text(u), ignore=ctx.competitor_names):
        return [_skipped(name, NON_ENGLISH) for name in ELEMENTS]

    route = _route(u)
    competitors = [n for n in ctx.competitor_names if n.casefold() != u.brand.casefold()]
    hook, body, offer = _hook(u, ctx, route), _body(u, route), _offer(u, route)

    combined = {name: dict(p.fields) for name, p in (("hook", hook), ("body", body), ("offer", offer)) if p.present}
    ref = _prepared_image(u) if route != "search" else None
    if combined and ref is not None:
        combined["visual"] = ref
    whole = (
        Element("whole", combined, "hook_body_offer", None, None) if combined else _skipped("whole", NO_AD_TEXT)
    )
    page_reason = _page_reason(u)
    if page_reason is None and u.page is not None:
        page, match = _page(u.page), _match(u, u.page, hook, body, offer)
    else:
        page, match = _skipped("page", page_reason or NO_PAGE), _skipped("match", page_reason or NO_PAGE)
    out = {
        "hook": _from_part("hook", hook, _facts(hook, competitors, hook=True) if hook.present else None),
        "body": _from_part("body", body, _facts(body, competitors) if body.present else None),
        "offer": _from_part("offer", offer),
        "visual": _visual(u, route),
        "whole": whole,
        "page": page,
        "match": match,
        "subject": _subject(u, ctx, hook, body),
    }
    return [out[name] for name in ELEMENTS]
