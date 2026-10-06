"""Which judgments a review session shows, in order.

1. Judgments routed to a human (routed_to = 'human'), oldest first.
2. Then a stratified random sample of the rest: strata are (platform, format, brand), visited
   round-robin in random order, each stratum shuffled, so a small session still spans them all.
3. (Publication-critical judgments join in B2.)

Only current judgments of current variants are queued (see answers.judgments_sql), minus those already
confirmed or corrected. Skipped ones stay eligible. The queue is capped at the workspace's
review_capacity_minutes at SECONDS_PER_JUDGMENT each; what doesn't fit rolls to the next session,
and because human-routed items are taken oldest first, the oldest are never starved.
"""

from __future__ import annotations

import random
import sqlite3
from collections import defaultdict

from adsaudit.config.schema import Workspace
from adsaudit.review.answers import CURRENT_JUDGMENTS_SQL

SECONDS_PER_JUDGMENT = 20

_UNREVIEWED = f"""
SELECT c.* FROM ({CURRENT_JUDGMENTS_SQL}) c
WHERE NOT EXISTS (
    SELECT 1 FROM reviews r WHERE r.judgment_id = c.judgment_id AND r.decision IN ('confirm', 'correct'))
ORDER BY c.at, c.judgment_id
"""


def capacity(ws: Workspace) -> int:
    """Judgments that fit in one session."""
    return ws.review_capacity_minutes * 60 // SECONDS_PER_JUDGMENT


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


def build_queue(conn: sqlite3.Connection, ws: Workspace, *, seed: int | None = None) -> list[int]:
    """Judgment ids for one review session, in order, capped by capacity(ws)."""
    cap = capacity(ws)
    if cap == 0:
        return []
    rows = conn.execute(_UNREVIEWED).fetchall()
    human = [r["judgment_id"] for r in rows if r["routed_to"] == "human"]
    rest = [r for r in rows if r["routed_to"] != "human"]
    return (human + _stratified(rest, random.Random(seed)))[:cap]
