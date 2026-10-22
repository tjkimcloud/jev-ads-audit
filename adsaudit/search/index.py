"""The full-text index behind `adsaudit search`, and candidate selection.

Units: one creative unit per current variant (the `current_variants` view), as in the elements
stage. A unit's text is its headline, body, description and CTA, then its current carousel card
headlines and OCR text in asset order, with repeats dropped (compared ignoring case and spacing),
one piece per line. Units with no text are left out.

`ad_text_fts` (migration 0004) holds that text per unit. `refresh_text_index` rebuilds it in one
transaction; `index_is_stale` compares a cheap signature of the current data (unit and asset
counts, newest observation, text length) with the one stored at the last refresh. `search`
refreshes when stale, and `run` refreshes after normalize.

Queries: user input never reaches FTS5 syntax. `query_terms` keeps only runs of word characters
(so quotes, operators, column filters, parentheses and `*` can't appear), after NFKC,
casefolding and dropping combining marks, de-duplicated, with common English stopwords dropped when other words remain. Each term becomes a
quoted prefix query ("term"*), OR-ed together, plus the whole query as a quoted phrase so ads
with the exact phrase rank first (bm25).

Candidates (`select_candidates`): with at most SMALL_CORPUS_MAX units after filters, every unit
is a candidate (keyword hits first), so Jev can catch paraphrases that share no word with the
query. Above that, the FTS_TOP_N best keyword hits. Keyword-only mode (--no-jev): every keyword
hit, in bm25 order.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field

from adsaudit.db.connection import transaction
from adsaudit.errors import UserError
from adsaudit.ops.manifest import utc_now

SMALL_CORPUS_MAX = 400
FTS_TOP_N = 300
MAX_TERMS = 16
MAX_TERM_CHARS = 64

_WORD = re.compile(r"\w+")
_SPACE = re.compile(r"\s+")
STOPWORDS = frozenset(
    "a an and are as at be but by for from how in into is it its of on or our that the their this to "
    "was we what when with you your".split()
)


def _fold(text: str) -> str:
    """NFKC, casefold, then drop combining marks, so decomposed accents, dotted capitals (İ) and
    fullwidth letters give one plain word each, as the index's remove_diacritics tokenizer sees them."""
    folded = unicodedata.normalize("NFKC", str(text)).casefold()
    stripped = "".join(c for c in unicodedata.normalize("NFD", folded) if not unicodedata.combining(c))
    return unicodedata.normalize("NFC", stripped)


def query_terms(query: str) -> list[str]:
    """Searchable words of the query: normalised (see _fold), de-duplicated, stopwords dropped
    unless that leaves nothing. At most MAX_TERMS words of at most MAX_TERM_CHARS characters each."""
    words: list[str] = []
    for word in _WORD.findall(_fold(query)):
        word = word.strip("_")[:MAX_TERM_CHARS]
        if word and word not in words:
            words.append(word)
    content = [w for w in words if w not in STOPWORDS]
    return (content or words)[:MAX_TERMS]


def fts_expression(query: str) -> str:
    """A MATCH expression for the query that can't contain FTS5 syntax. UserError if no words."""
    terms = query_terms(query)
    if not terms:
        raise UserError(f"search query {query[:60]!r} has no searchable words")
    # Terms are runs of \w only, so they can't contain '"'; quoting turns keywords like NEAR,
    # AND, OR and NOT into plain strings.
    parts = [f'"{t}"*' for t in terms]
    if len(terms) > 1:
        parts.insert(0, '"' + " ".join(terms) + '"')
    return " OR ".join(parts)


# --- units --------------------------------------------------------------------------------------


@dataclass
class Unit:
    unit_id: str
    record_id: str
    brand: str
    platform: str
    is_subject: bool
    headline: str | None = None
    body: str | None = None
    description: str | None = None
    cta: str | None = None
    card_headlines: list[str] = field(default_factory=list)
    ocr: list[str] = field(default_factory=list)
    library_url: str | None = None
    destination_url: str | None = None
    concept_id: str | None = None  # None until the concepts stage has grouped this variant
    representative: str | None = None  # the concept's representative variant id

    def pieces(self) -> list[str]:
        """The unit's text pieces in index order, repeats dropped."""
        out: list[str] = []
        seen: set[str] = set()
        for text in (self.headline, self.body, self.description, self.cta, *self.card_headlines, *self.ocr):
            if not isinstance(text, str) or not text.strip():
                continue
            key = _SPACE.sub(" ", text).strip().casefold()
            if key not in seen:
                seen.add(key)
                out.append(text.strip())
        return out

    @property
    def text(self) -> str:
        return "\n".join(self.pieces())

    @property
    def link(self) -> str:
        return self.library_url or self.destination_url or ""


def load_units(
    conn: sqlite3.Connection,
    *,
    brand: str | None = None,
    platform: str | None = None,
    competitors_only: bool = False,
) -> dict[str, Unit]:
    """Current units that have text, by unit id (sorted), filtered by exact brand and platform."""
    where, args = [], []
    if brand is not None:
        where.append("a.brand = ?")
        args.append(brand)
    if platform is not None:
        where.append("a.platform = ?")
        args.append(platform)
    if competitors_only:
        where.append("a.is_subject_brand = 0")
    sql = (
        "SELECT v.variant_id, v.record_id, v.headline, v.body, v.description, v.cta_text, v.destination_url_clean, "
        "a.brand, a.platform, a.is_subject_brand, a.library_url, vc.concept_id, c.representative_variant_id "
        "FROM current_variants v JOIN ads a ON a.record_id = v.record_id "
        "LEFT JOIN variant_concepts vc ON vc.variant_id = v.variant_id LEFT JOIN concepts c ON c.concept_id = vc.concept_id"
        + (" WHERE " + " AND ".join(where) if where else "")
        + " ORDER BY v.variant_id"
    )
    units: dict[str, Unit] = {}
    for r in conn.execute(sql, args):
        units[r["variant_id"]] = Unit(
            unit_id=r["variant_id"], record_id=r["record_id"], brand=r["brand"], platform=r["platform"],
            is_subject=bool(r["is_subject_brand"]), headline=r["headline"], body=r["body"],
            description=r["description"], cta=r["cta_text"], library_url=r["library_url"],
            destination_url=r["destination_url_clean"], concept_id=r["concept_id"],
            representative=r["representative_variant_id"],
        )
    if units:
        for r in conn.execute(
            "SELECT variant_id, card_headline, ocr_text FROM current_assets ORDER BY variant_id, position, asset_id"
        ):
            unit = units.get(r["variant_id"])
            if unit is None:
                continue
            if r["card_headline"]:
                unit.card_headlines.append(r["card_headline"])
            if r["ocr_text"]:
                unit.ocr.append(r["ocr_text"])
    return {uid: u for uid, u in units.items() if u.pieces()}


# --- index --------------------------------------------------------------------------------------


def _signature(conn: sqlite3.Connection) -> str:
    v = conn.execute(
        "SELECT COUNT(*), TOTAL(LENGTH(COALESCE(headline, '')) + LENGTH(COALESCE(body, '')) "
        "+ LENGTH(COALESCE(description, '')) + LENGTH(COALESCE(cta_text, ''))) FROM current_variants"
    ).fetchone()
    a = conn.execute(
        "SELECT COUNT(*), TOTAL(LENGTH(COALESCE(card_headline, '')) + LENGTH(COALESCE(ocr_text, ''))) FROM current_assets"
    ).fetchone()
    newest = conn.execute("SELECT MAX(last_collected_at), MAX(last_observed_run) FROM ads").fetchone()
    return json.dumps([v[0], v[1], a[0], a[1], newest[0], newest[1]])


def index_is_stale(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT signature FROM text_index_state WHERE id = 1").fetchone()
    return row is None or row["signature"] != _signature(conn)


def refresh_text_index(conn: sqlite3.Connection) -> int:
    """Rebuild ad_text_fts from the current units. Returns how many units were indexed.
    Must not be called inside an open transaction (it opens its own)."""
    with transaction(conn):
        units = load_units(conn)
        conn.execute("DELETE FROM ad_text_fts")
        conn.executemany(
            "INSERT INTO ad_text_fts (unit_id, brand, platform, text) VALUES (?, ?, ?, ?)",
            [(u.unit_id, u.brand, u.platform, u.text) for u in units.values()],
        )
        conn.execute(
            "INSERT INTO text_index_state (id, signature, refreshed_at) VALUES (1, ?, ?) "
            "ON CONFLICT (id) DO UPDATE SET signature = excluded.signature, refreshed_at = excluded.refreshed_at",
            (_signature(conn), utc_now()),
        )
    return len(units)


def ensure_text_index(conn: sqlite3.Connection) -> bool:
    """Refresh the index if it is stale. Returns True if it was rebuilt."""
    if index_is_stale(conn):
        refresh_text_index(conn)
        return True
    return False


def fts_ranked(conn: sqlite3.Connection, query: str) -> list[tuple[str, float]]:
    """(unit_id, bm25) for every unit matching the query, best first (bm25 is lower = better)."""
    rows = conn.execute(
        "SELECT unit_id, bm25(ad_text_fts) AS score FROM ad_text_fts WHERE ad_text_fts MATCH ? "
        "ORDER BY score, unit_id",
        (fts_expression(query),),
    )
    return [(r["unit_id"], float(r["score"])) for r in rows]


def select_candidates(
    conn: sqlite3.Connection, query: str, units: dict[str, Unit], *, keyword_only: bool = False
) -> tuple[list[str], str]:
    """(candidate unit ids, mode) where mode is "keyword", "all" or "fts". See the module docstring."""
    hits = [uid for uid, _ in fts_ranked(conn, query) if uid in units]
    if keyword_only:
        return hits, "keyword"
    if len(units) <= SMALL_CORPUS_MAX:
        hit_set = set(hits)
        return hits + [uid for uid in units if uid not in hit_set], "all"
    return hits[:FTS_TOP_N], "fts"
