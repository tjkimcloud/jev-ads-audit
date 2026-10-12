"""Which judgments a review session shows, in order.

Card mode (one judgment per screen, `build_queue`):
1. Judgments routed to a human (routed_to = 'human'), oldest first.
2. Then a stratified random sample of the rest: strata are (platform, format, brand), visited
   round-robin in random order, each stratum shuffled, so a small session still spans them all.
3. (Publication-critical judgments join in B2.)
Capped at the workspace's review_capacity_minutes at SECONDS_PER_JUDGMENT each.

Ad view (one creative unit per screen, `build_ad_queue`): units are grouped by brand; within a
brand, units holding a human-routed judgment come first (oldest first), then the rest
round-robin over (platform, format). Brands are then visited round-robin in random order, so
`max_ads` (the `--ads N` cap) spreads evenly across brands. Each unit lists its judgments in
element order (hook, body, offer, ...), then judgment id. Capped at review_capacity_minutes at
SECONDS_PER_ROW per judgment, counting whole units only (at least one unit, even if it alone
runs over).

Both: only current judgments of current variants (see answers.judgments_sql), minus those already
confirmed or corrected; skipped ones stay eligible. `questions` keeps only those question ids
(a noul_per_option id "q.option" matches "q"). What doesn't fit rolls to the next session, and
because human-routed items are taken oldest first, the oldest are never starved.
"""

from __future__ import annotations

import random
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Hashable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from adsaudit.config.schema import Workspace
from adsaudit.review.answers import CURRENT_JUDGMENTS_SQL

SECONDS_PER_JUDGMENT = 20  # card mode: reading the ad again for every question
SECONDS_PER_ROW = 8  # ad view: the ad is read once, then each row is a glance

# `review --focus`: the questions a demand-gen marketer cares about most.
FOCUS_QUESTIONS = (
    "hook_type", "primary_pain", "main_promise", "offer_type",
    "proof_in_copy", "primary_persona", "awareness_stage", "tone",
)

ELEMENT_ORDER = ("hook", "body", "offer", "visual", "whole", "page", "match", "subject")

_UNREVIEWED = f"""
SELECT c.* FROM ({CURRENT_JUDGMENTS_SQL}) c
WHERE NOT EXISTS (
    SELECT 1 FROM reviews r WHERE r.judgment_id = c.judgment_id AND r.decision IN ('confirm', 'correct'))
ORDER BY c.at, c.judgment_id
"""

T = TypeVar("T")


@dataclass(frozen=True)
class AdItem:
    """One ad-view screen: a creative unit and its queued judgment ids, in display order."""

    unit_id: str
    judgment_ids: list[int]


def capacity(ws: Workspace) -> int:
    """Judgments that fit in one card-mode session."""
    return ws.review_capacity_minutes * 60 // SECONDS_PER_JUDGMENT


def ad_capacity(ws: Workspace) -> int:
    """Judgment rows that fit in one ad-view session."""
    return ws.review_capacity_minutes * 60 // SECONDS_PER_ROW


def wanted(question_id: str, questions: Collection[str] | None) -> bool:
    """True when the question passes the filter (None = no filter)."""
    return questions is None or question_id in questions or question_id.split(".", 1)[0] in questions


def _round_robin(items: Sequence[T], key: dict[T, Hashable], rng: random.Random) -> list[T]:
    """Items grouped by key, each group shuffled, groups visited round-robin in random order."""
    strata: dict[Hashable, list[T]] = defaultdict(list)
    for item in items:
        strata[key[item]].append(item)
    groups = [strata[k] for k in sorted(strata, key=repr)]
    rng.shuffle(groups)
    for g in groups:
        rng.shuffle(g)
    out: list[T] = []
    depth = max((len(g) for g in groups), default=0)
    for i in range(depth):
        out.extend(g[i] for g in groups if i < len(g))
    return out


def _stratified(rows: list[sqlite3.Row], rng: random.Random) -> list[int]:
    strata: dict[tuple, list[int]] = defaultdict(list)
    for r in rows:
        strata[(r["platform"], r["format"], r["brand"])].append(r["judgment_id"])
    groups = [strata[k] for k in sorted(strata)]
    rng.shuffle(groups)
    for g in groups:
        rng.shuffle(g)
    out: list[int] = []
    depth = max((len(g) for g in groups), default=0)
    for i in range(depth):
        out.extend(g[i] for g in groups if i < len(g))
    return out


def _rows(conn: sqlite3.Connection, questions: Collection[str] | None) -> list[sqlite3.Row]:
    wanted_set = set(questions) if questions is not None else None
    return [r for r in conn.execute(_UNREVIEWED).fetchall() if wanted(r["question_id"], wanted_set)]


def _unit_order(rows: list[sqlite3.Row], rng: random.Random) -> list[str]:
    """Unit ids: per brand human-routed first (oldest first), then the rest; brands round-robin."""
    info: dict[str, dict] = {}
    for r in rows:
        u = info.setdefault(r["unit_id"], {"brand": r["brand"], "stratum": (r["platform"], r["format"]), "human_at": None})
        if r["routed_to"] == "human" and (u["human_at"] is None or r["at"] < u["human_at"]):
            u["human_at"] = r["at"]
    by_brand: dict[str, list[str]] = defaultdict(list)
    for unit_id in sorted(info):
        by_brand[info[unit_id]["brand"]].append(unit_id)
    per_brand: dict[str, list[str]] = {}
    for brand in sorted(by_brand):
        units = by_brand[brand]
        human = sorted((u for u in units if info[u]["human_at"] is not None), key=lambda u: (info[u]["human_at"], u))
        rest = [u for u in units if info[u]["human_at"] is None]
        per_brand[brand] = human + _round_robin(rest, {u: info[u]["stratum"] for u in rest}, rng)
    brand_lists = [per_brand[b] for b in sorted(per_brand)]
    rng.shuffle(brand_lists)
    out: list[str] = []
    for i in range(max((len(g) for g in brand_lists), default=0)):
        out.extend(g[i] for g in brand_lists if i < len(g))
    return out


def build_queue(
    conn: sqlite3.Connection,
    ws: Workspace,
    *,
    seed: int | None = None,
    questions: Collection[str] | None = None,
    max_ads: int | None = None,
) -> list[int]:
    """Judgment ids for one card-mode session, in order, capped by capacity(ws).

    max_ads keeps only judgments of the first max_ads units in ad-view order (stratified across brands).
    """
    cap = capacity(ws)
    if cap == 0:
        return []
    rows = _rows(conn, questions)
    if max_ads is not None:
        keep = set(_unit_order(rows, random.Random(seed))[:max_ads])
        rows = [r for r in rows if r["unit_id"] in keep]
    human = [r["judgment_id"] for r in rows if r["routed_to"] == "human"]
    rest = [r for r in rows if r["routed_to"] != "human"]
    return (human + _stratified(rest, random.Random(seed)))[:cap]


def build_ad_queue(
    conn: sqlite3.Connection,
    ws: Workspace,
    *,
    seed: int | None = None,
    questions: Collection[str] | None = None,
    max_ads: int | None = None,
) -> list[AdItem]:
    """Ad-view screens for one session, in order, capped by ad_capacity(ws) and max_ads."""
    cap = ad_capacity(ws)
    if cap == 0:
        return []
    rows = _rows(conn, questions)
    by_unit: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        by_unit[r["unit_id"]].append(r)
    rank = {e: i for i, e in enumerate(ELEMENT_ORDER)}
    out: list[AdItem] = []
    used = 0
    for unit_id in _unit_order(rows, random.Random(seed)):
        if max_ads is not None and len(out) >= max_ads:
            break
        unit_rows = sorted(by_unit[unit_id], key=lambda r: (rank.get(r["element"], len(rank)), r["element"], r["judgment_id"]))
        if out and used + len(unit_rows) > cap:
            break
        out.append(AdItem(unit_id, [r["judgment_id"] for r in unit_rows]))
        used += len(unit_rows)
    return out
