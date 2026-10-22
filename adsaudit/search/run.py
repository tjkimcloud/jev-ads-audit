"""`adsaudit search QUERY`: the competitor ads that use or are about a topic, with their angles.

Steps:
  1. Validate the arguments (brand and platform against the workspace, min relevance in [0, 1],
     a query with searchable words) before touching anything.
  2. Refresh the text index if stale, load the current units (filters applied) and select
     candidates (adsaudit.search.index).
  3. Under a 'maintenance' run (manifest command "search"): show the Jev estimate for the cache
     misses, ask for confirmation when it is above budgets.confirm_above_usd (x HEADROOM, as in
     `run`) unless yes=True, and check relevance (adsaudit.search.relevance). With no_jev=True
     the keyword hits are the matches, in bm25 order, at no cost.
  4. Matches: relevance >= min_relevance and role != none, ranked by relevance, then role
     (central > secondary > passing), then unit id. Attach angles, summarize, write the report
     files and persist `searches` / `search_results` (every match; `limit` only caps what is
     shown). Every other checked candidate is persisted too (matched = 0), and when nothing
     matched the CLOSEST_N best of them are shown as "closest ads", so an empty result can be
     checked. The topic is normalised first (relevance.normalize_topic) and stored that way.
  5. If more than FAILED_SHARE_LIMIT of the candidates failed transiently, `incomplete` is set
     (the CLI warns and exits 3).
The run finishes succeeded, or failed on any error, a declined confirmation, or the spend cap
(answers paid for so far stay cached, so a rerun pays only for the rest).
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database, transaction
from adsaudit.errors import UserError
from adsaudit.judge.client import PROVIDERS, JevFatalError, resolve_provider
from adsaudit.ops.estimate import HEADROOM
from adsaudit.ops.manifest import finish_run, new_run_id, start_run, utc_now
from adsaudit.packs import load_packs
from adsaudit.paths import WorkspacePaths
from adsaudit.search.index import ensure_text_index, fts_expression, load_units, select_candidates
from adsaudit.search.relevance import ROLES, check_relevance, normalize_topic, plan, summarize_estimate
from adsaudit.search.report import COUNT_MODES, AngleSummary, Match, attach_angles, summarize, write_reports

ROLE_ORDER = {role: i for i, role in enumerate(ROLES)}
CLOSEST_N = 5
FAILED_SHARE_LIMIT = 0.2


def too_many_failures(failed: int, candidates: int) -> bool:
    """More than FAILED_SHARE_LIMIT of the candidates couldn't be checked: the result is incomplete."""
    return candidates > 0 and failed / candidates > FAILED_SHARE_LIMIT


@dataclass(frozen=True)
class SearchOptions:
    query: str
    brand: str | None = None
    platform: str | None = None
    limit: int = 20
    min_relevance: float = 0.5
    competitors_only: bool = False
    no_jev: bool = False
    yes: bool = False
    concurrency: int = 8
    count: str = "concepts"  # angle summary: "concepts" (each concept once) or "variants"


@dataclass
class SearchOutcome:
    search_id: str
    run_id: str
    workspace: str
    query: str
    filters: dict
    mode: str  # "all" | "fts" | "keyword"
    corpus: int  # current units with text, after filters
    candidates: int
    matches: list[Match]
    shown: list[Match]
    summary: AngleSummary
    closest: list[Match] = field(default_factory=list)  # best non-matches, only when nothing matched
    calls: int = 0
    cache_hits: int = 0
    failed: int = 0
    cost_usd: float = 0.0
    md_path: Path | None = None
    csv_path: Path | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def incomplete(self) -> bool:
        return too_many_failures(self.failed, self.candidates)

    @property
    def filters_text(self) -> str:
        f = self.filters
        parts = [f"brand {f['brand']}" if f["brand"] else None, f"platform {f['platform']}" if f["platform"] else None,
                 "competitors only" if f["competitors_only"] else None]
        if not f["no_jev"]:
            parts.append(f"min relevance {f['min_relevance']:g}")
        return ", ".join(p for p in parts if p) or "none"

    @property
    def mode_text(self) -> str:
        if self.mode == "all":
            return f"all {self.corpus} current units (small corpus: Jev checks every ad, so paraphrases are found)"
        if self.mode == "fts":
            return f"the {self.candidates} best keyword matches of {self.corpus} current units"
        return f"{self.candidates} keyword matches of {self.corpus} current units (--no-jev: no relevance check)"


def _brand(ws: Workspace, name: str | None) -> str | None:
    if name is None:
        return None
    for b in ws.brands:
        if b.name.casefold() == name.strip().casefold():
            return b.name
    raise UserError(f"unknown brand {name!r}; this workspace has: {', '.join(b.name for b in ws.brands)}")


def _platform(ws: Workspace, name: str | None) -> str | None:
    if name is None:
        return None
    channels = [c.value for c in ws.channels]
    value = name.strip().lower()
    if value not in channels:
        raise UserError(f"platform {name!r} is not a channel of this workspace ({', '.join(channels)})")
    return value


def _check(opts: SearchOptions) -> None:
    mr = opts.min_relevance
    if isinstance(mr, bool) or not isinstance(mr, (int, float)) or not math.isfinite(mr) or not 0 <= mr <= 1:
        raise UserError(f"--min-relevance must be a number from 0 to 1, got {mr!r}")
    if isinstance(opts.limit, bool) or not isinstance(opts.limit, int) or opts.limit < 1:
        raise UserError(f"--limit must be a whole number of at least 1, got {opts.limit!r}")
    if opts.count not in COUNT_MODES:
        raise UserError(f"--count must be one of {', '.join(COUNT_MODES)}, got {opts.count!r}")
    fts_expression(opts.query)  # UserError when the query has no searchable words


def _model(ws: Workspace) -> str | None:
    try:
        return PROVIDERS[resolve_provider(ws.providers.get("judge"))]["model"]
    except JevFatalError:
        return None


def run_search(
    paths: WorkspacePaths,
    ws: Workspace,
    opts: SearchOptions,
    *,
    confirm: Callable[[str], bool],
    out: Callable[[str], None],
) -> SearchOutcome:
    """Run one search (see the module docstring). Raises UserError for anything the user can fix."""
    _check(opts)
    topic = normalize_topic(opts.query)
    brand, platform = _brand(ws, opts.brand), _platform(ws, opts.platform)
    resolved = load_packs(ws.packs)
    filters = {
        "brand": brand, "platform": platform, "competitors_only": opts.competitors_only,
        "min_relevance": float(opts.min_relevance), "limit": opts.limit, "no_jev": opts.no_jev,
    }
    manifest = {
        "command": "search", "query": topic, "query_as_typed": opts.query, "filters": filters,
        "model": None if opts.no_jev else _model(ws), "providers": dict(ws.providers),
        "pack_version": resolved.pack_version, "count": opts.count,
    }

    with database(paths.db) as conn:
        if ensure_text_index(conn):
            out("Text index refreshed.")
        units = load_units(conn, brand=brand, platform=platform, competitors_only=opts.competitors_only)
        candidate_ids, mode = select_candidates(conn, topic, units, keyword_only=opts.no_jev)
        with transaction(conn):
            run_id = start_run(conn, ws.name, "maintenance", manifest)
        status = "failed"
        try:
            outcome = SearchOutcome(
                search_id=new_run_id(), run_id=run_id, workspace=ws.name, query=topic, filters=filters,
                mode=mode, corpus=len(units), candidates=len(candidate_ids), matches=[], shown=[],
                summary=summarize([], resolved, opts.count),
            )
            others: list[Match] = []
            if opts.no_jev:
                matches = [Match(units[uid], None, None) for uid in candidate_ids]
            else:
                matches, others = _relevance_matches(
                    conn, ws, paths, topic, opts, run_id, units, candidate_ids, outcome, confirm, out
                )
            for rank, m in enumerate(matches + others, 1):
                m.rank = rank
            outcome.closest = [] if matches else others[:CLOSEST_N]
            attach_angles(conn, matches + outcome.closest)
            outcome.matches = matches
            outcome.shown = matches[: opts.limit]
            outcome.summary = summarize(matches, resolved, opts.count)
            outcome.md_path, outcome.csv_path = write_reports(paths.root / "reports", outcome)
            with transaction(conn):
                conn.execute(
                    "INSERT INTO searches (search_id, run_id, query, filters, created_at, candidates, matches, cost_usd) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (outcome.search_id, run_id, topic, json.dumps(filters, sort_keys=True), utc_now(),
                     outcome.candidates, len(matches), outcome.cost_usd),
                )
                conn.executemany(
                    "INSERT INTO search_results (search_id, unit_id, relevance, role, rank, matched) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    [(outcome.search_id, m.unit.unit_id, m.relevance, m.role, m.rank, 1) for m in matches]
                    + [(outcome.search_id, m.unit.unit_id, m.relevance, m.role, m.rank, 0) for m in others],
                )
            status = "succeeded"
        finally:
            with transaction(conn):
                finish_run(conn, run_id, status)
    return outcome


def _relevance_matches(
    conn, ws, paths, topic, opts, run_id, units, candidate_ids, outcome, confirm, out
) -> tuple[list[Match], list[Match]]:
    """(matches, every other checked candidate), each ranked."""
    planned = plan(ws, paths.root, topic, [units[uid] for uid in candidate_ids])
    out(summarize_estimate(planned))
    gated = planned.est_usd * HEADROOM
    threshold = ws.budgets.confirm_above_usd
    if planned.misses and not opts.yes and gated > threshold:
        prompt = (
            f"Search estimate ${gated:.4f} (x{HEADROOM:g} headroom, cache hits excluded) is above "
            f"confirm_above_usd ${threshold:.2f}. Continue?"
        )
        if not confirm(prompt):
            raise UserError(
                f"search not confirmed; run {run_id} stopped before calling Jev "
                "(rerun with --yes to skip the question, or --no-jev for a free keyword search)"
            )
    report = check_relevance(conn, ws, run_id, planned, ws_root=paths.root, concurrency=opts.concurrency)
    outcome.calls, outcome.cache_hits, outcome.failed = report.calls, report.cache_hits, report.failed
    outcome.cost_usd = report.cost_usd
    outcome.warnings = list(report.warnings)
    for warning in report.warnings:
        out(f"warning: {warning}")
    if report.stopped == "budget":
        raise UserError(
            f"search stopped at the Jev spend cap; run {run_id} marked failed. Answers so far are cached, so a "
            f"rerun pays only for the rest; raise budgets.per_run_usd.jev to continue. ({report.message})"
        )
    if report.failed:
        out(f"warning: {report.failed} candidate(s) could not be checked and are left out (see run {run_id} failures).")
    checked = [Match(units[uid], r.p, r.role) for uid, r in report.results.items()]
    checked.sort(key=lambda m: (-m.relevance, ROLE_ORDER[m.role], m.unit.unit_id))
    matches = [m for m in checked if m.relevance >= opts.min_relevance and m.role != "none"]
    others = [m for m in checked if not (m.relevance >= opts.min_relevance and m.role != "none")]
    return matches, others
