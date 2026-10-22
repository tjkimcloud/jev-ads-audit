"""Concepts: group the current variants that are the same creative idea, so reports count it once.

Library data repeats creatives: one executive's post promoted five times, one image ad with
identical copy under four IDs. Counting per variant lets one idea dominate a brand's profile.

Rules (pure code, no Jev; groups never cross brand + platform):
  a. Exact: the normalised copy (`concept_text`: headline + body + CTA, NFKC, casefolded, URLs,
     tracking parameters and %PLACEHOLDER% / {{placeholder}} tokens removed, whitespace collapsed)
     is identical -> same concept.
  b. Near duplicate: Jaccard similarity of word 3-shingles >= JACCARD_MIN, and, when both variants
     have a hashed image (the first non-logo current asset with a phash, a 64-bit dHash from the
     media stage), a Hamming distance of at most HAMMING_MAX bits -> same concept.
  Links are merged with union-find, so A~B and B~C put A, B and C together. Variants whose copy
  has no headline or body (empty or CTA-only) are never grouped by text: "Learn more" alone is
  not a concept.

concept_id: sha256 of the sorted member variant ids joined by newlines, first 16 hex characters,
so a rerun on the same data gives the same ids. Representative: the earliest-collected member
(the ad's first observing run, then first_seen, then record and version order). The tables are
rebuilt in full on every run (cheap); only current variants get a row.

Not done in v1: the plan's Jev `same_concept` tie-breaker for borderline pairs. Exact copy with
different images is still one concept (rule a has no image gate), which treats an A/B test of
pictures under the same copy as one idea.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field

from adsaudit.db.connection import transaction

JACCARD_MIN = 0.85
HAMMING_MAX = 8
SHINGLE = 3

_URL = re.compile(r"(?:https?://|www\.)\S+", re.I)
_TRACKING = re.compile(r"\b(?:utm_[a-z]+|fbclid|gclid|msclkid|li_fat_id|trk)=\S*", re.I)
_PLACEHOLDER = re.compile(r"%[A-Za-z0-9_]+%|\{\{[^{}]*\}\}")
_SPACE = re.compile(r"\s+")
_WORD = re.compile(r"\w+")


def _norm(text: str | None) -> str:
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    text = _URL.sub(" ", text)
    text = _TRACKING.sub(" ", text)
    text = _PLACEHOLDER.sub(" ", text)
    return _SPACE.sub(" ", text.casefold()).strip()


def concept_text(headline: str | None, body: str | None, cta: str | None) -> str:
    """The normalised copy two variants must share to be exact duplicates ("" when nothing)."""
    parts = [_norm(headline), _norm(body), _norm(cta)]
    return " | ".join(parts) if any(parts) else ""


def shingles(text: str) -> frozenset[tuple[str, ...]]:
    """Word 3-shingles of normalised text (one shingle of all words when there are fewer)."""
    words = _WORD.findall(text)
    if len(words) < SHINGLE:
        return frozenset([tuple(words)]) if words else frozenset()
    return frozenset(tuple(words[i : i + SHINGLE]) for i in range(len(words) - SHINGLE + 1))


def jaccard(a: frozenset, b: frozenset) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def hamming(a: str, b: str) -> int:
    return (int(a, 16) ^ int(b, 16)).bit_count()


@dataclass
class _Unit:
    variant_id: str
    brand: str
    platform: str
    order: tuple
    key: str
    groupable: bool
    shingles: frozenset = frozenset()
    phash: str | None = None


@dataclass
class ConceptsReport:
    variants: int = 0
    concepts: int = 0
    repeated: int = 0  # concepts with more than one variant
    by_brand: dict[tuple[str, str], tuple[int, int]] = field(default_factory=dict)  # (variants, concepts)

    def summary(self) -> str:
        return (
            f"concepts: {self.variants} current variant{'s' if self.variants != 1 else ''} -> "
            f"{self.concepts} concept{'s' if self.concepts != 1 else ''} ({self.repeated} repeated)"
        )

    def lines(self) -> list[str]:
        out = [self.summary()]
        for (brand, platform), (v, c) in sorted(self.by_brand.items()):
            out.append(f"  {brand} / {platform}: {v} variant{'s' if v != 1 else ''} -> {c} concept{'s' if c != 1 else ''}")
        return out


@dataclass(frozen=True)
class ConceptRef:
    concept_id: str
    representative: str
    size: int


_HEX16 = re.compile(r"^[0-9a-fA-F]{16}$")


def _load(conn: sqlite3.Connection) -> list[_Unit]:
    phashes: dict[str, str] = {}
    for r in conn.execute(
        "SELECT variant_id, phash FROM current_assets WHERE kind != 'logo' AND phash IS NOT NULL "
        "ORDER BY variant_id, position, asset_id"
    ):
        if _HEX16.match(r["phash"] or ""):
            phashes.setdefault(r["variant_id"], r["phash"])
    units = []
    for r in conn.execute(
        "SELECT v.variant_id, v.version_index, v.headline, v.body, v.cta_text, a.brand, a.platform, a.record_id, "
        "COALESCE(a.first_observed_run, a.last_observed_run) AS first_run, a.first_seen "
        "FROM current_variants v JOIN ads a ON a.record_id = v.record_id"
    ):
        key = concept_text(r["headline"], r["body"], r["cta_text"])
        groupable = bool(_norm(r["headline"]) or _norm(r["body"]))
        order = (r["first_run"] is None, r["first_run"] or "", r["first_seen"] is None, r["first_seen"] or "",
                 r["record_id"], r["version_index"], r["variant_id"])
        units.append(_Unit(r["variant_id"], r["brand"], r["platform"], order, key, groupable,
                           shingles(key) if groupable else frozenset(), phashes.get(r["variant_id"])))
    return units


def _near(a: _Unit, b: _Unit) -> bool:
    small, big = sorted((len(a.shingles), len(b.shingles)))
    if not small or small / big < JACCARD_MIN:  # Jaccard can't reach the bar
        return False
    if jaccard(a.shingles, b.shingles) < JACCARD_MIN:
        return False
    return a.phash is None or b.phash is None or hamming(a.phash, b.phash) <= HAMMING_MAX


def group(units: list[_Unit]) -> list[tuple[list[_Unit], str]]:
    """Union-find over one brand + platform's units -> [(members, method)]."""
    parent = list(range(len(units)))
    near = [False] * len(units)

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int, is_near: bool) -> None:
        ri, rj = find(i), find(j)
        if ri == rj:
            return
        parent[rj] = ri
        near[ri] = near[ri] or near[rj] or is_near

    first_with_key: dict[str, int] = {}
    for i, u in enumerate(units):
        if u.groupable:
            if u.key in first_with_key:
                union(first_with_key[u.key], i, False)
            else:
                first_with_key[u.key] = i
    candidates = [i for i, u in enumerate(units) if u.groupable]
    for x, i in enumerate(candidates):
        for j in candidates[x + 1 :]:
            if units[i].key != units[j].key and find(i) != find(j) and _near(units[i], units[j]):
                union(i, j, True)

    members: dict[int, list[int]] = defaultdict(list)
    for i in range(len(units)):
        members[find(i)].append(i)
    out = []
    for root, idx in members.items():
        method = "single" if len(idx) == 1 else ("near" if near[root] else "exact")
        out.append(([units[i] for i in idx], method))
    return out


def concept_id(variant_ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(variant_ids)).encode("utf-8")).hexdigest()[:16]


def build_concepts(conn: sqlite3.Connection) -> ConceptsReport:
    """Rebuild concepts and variant_concepts from the current variants. Opens its own transaction."""
    by_scope: dict[tuple[str, str], list[_Unit]] = defaultdict(list)
    for u in _load(conn):
        by_scope[(u.brand, u.platform)].append(u)
    report = ConceptsReport()
    concept_rows, member_rows = [], []
    for scope, units in sorted(by_scope.items()):
        units.sort(key=lambda u: u.order)
        groups = group(units)
        report.by_brand[scope] = (len(units), len(groups))
        report.variants += len(units)
        report.concepts += len(groups)
        for members, method in groups:
            ids = [m.variant_id for m in members]
            cid = concept_id(ids)
            rep = min(members, key=lambda m: m.order).variant_id
            if len(members) > 1:
                report.repeated += 1
            concept_rows.append((cid, scope[0], scope[1], method, len(members), rep))
            member_rows.extend((vid, cid) for vid in ids)
    with transaction(conn):
        conn.execute("DELETE FROM variant_concepts")
        conn.execute("DELETE FROM concepts")
        conn.executemany(
            "INSERT INTO concepts (concept_id, brand, platform, method, size, representative_variant_id) "
            "VALUES (?, ?, ?, ?, ?, ?)", concept_rows)
        conn.executemany("INSERT INTO variant_concepts (variant_id, concept_id) VALUES (?, ?)", member_rows)
    return report


def concept_map(conn: sqlite3.Connection) -> dict[str, ConceptRef]:
    """variant_id -> its concept, for the variants that have one (empty before the first concepts run).
    Callers treat a variant without a row as a concept of its own."""
    return {
        r["variant_id"]: ConceptRef(r["concept_id"], r["representative_variant_id"], r["size"])
        for r in conn.execute(
            "SELECT vc.variant_id, c.concept_id, c.representative_variant_id, c.size FROM variant_concepts vc "
            "JOIN concepts c ON c.concept_id = vc.concept_id"
        )
    }
