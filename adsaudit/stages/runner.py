"""Run the pipeline stages in order under one run, with a cost gate before judge.

`run_pipeline` starts a `competitor` run whose manifest records the stages, the pack version, the
Jev model and the providers map, then runs the requested stages in STAGES order:

  collect    library collectors -> raw JSON files in <workspace>/raw/<run_id>/ (network, paid:
             see adsaudit.stages.collect); normalize then reads that folder instead of `raw_dir`
  normalize  raw JSON files in `raw_dir` -> advertisers, ads, variants, assets (then the search
             text index is rebuilt, see adsaudit.search.index)
  media      current image assets -> downloaded, prepared for Jev, stored under <workspace>/media
             (network: fetches ad images; `media_limit` caps the downloads)
  pages      distinct landing-page URLs of the current ads -> pages rows (extracted blocks, content
             hash, tags) and ad_pages links (network: keyless HTTP fetch, see adsaudit.stages.pages;
             `pages_limit` caps the fetches)
  elements   current variants -> element rows (page and match need a fetched page with status ok)
  concepts   current variants -> concepts (repeated creatives grouped; see adsaudit.stages.concepts)
  judge      pending elements -> Jev judgments

Before collect (and before the run starts) it prints the collect plan and its estimate and asks
`confirm(prompt)` when the estimate x HEADROOM is above `budgets.confirm_above_usd` (skipped with
yes=True). With dry_run=True and collect requested, nothing else happens: no provider calls, no
run, no files.

Before judge it plans a dry run and reports the estimate. If the estimate, padded by HEADROOM,
is above `budgets.confirm_above_usd`, it asks `confirm(prompt)` first (skipped with yes=True);
a "no" stops the run. With dry_run=True, judge only plans (normalize, media, pages and elements
are free, so they still run, as do concepts; media and pages do use the network). The run finishes as succeeded, or failed on any error, a declined
confirmation, or the Jev spend cap.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path

from adsaudit.config.schema import Workspace
from adsaudit.ops.spend_guard import SpendGuard
from adsaudit.stages.collect import CollectPlan, build_collectors, collect, plan_collect
from adsaudit.db.connection import database, transaction
from adsaudit.errors import UserError
from adsaudit.judge.client import PROVIDERS, JevFatalError, resolve_provider
from adsaudit.ops.estimate import HEADROOM
from adsaudit.ops.manifest import finish_run, start_run
from adsaudit.packs import HOOK_CANDIDATE_ID, ResolvedPacks, build_requests, load_packs
from adsaudit.paths import WorkspacePaths
from adsaudit.search.index import refresh_text_index
from adsaudit.stages.concepts import build_concepts
from adsaudit.stages.elements import build_elements
from adsaudit.stages.judge import judge
from adsaudit.stages.media import fetch_media
from adsaudit.stages.normalize import normalize
from adsaudit.stages.pages import fetch_pages

STAGES = ("collect", "normalize", "media", "pages", "elements", "concepts", "judge")


@dataclass(frozen=True)
class RunOptions:
    stages: tuple[str, ...]
    raw_dir: Path | None = None  # default: <workspace>/raw
    mode: str = "pilot"
    limit: int | None = None
    dry_run: bool = False
    yes: bool = False
    media_limit: int | None = None  # download at most N images in the media stage
    pages_limit: int | None = None  # fetch at most N landing pages in the pages stage
    channels: list[str] | None = None  # collect: only these channels
    brands: list[str] | None = None  # collect: only these brands
    ignore_canary: bool = False  # collect: report a canary halt as a warning and carry on
    # collect: (workspace, plan) -> {channel: Collector}; default builds Apify collectors from APIFY_TOKEN
    collector_factory: Callable[[Workspace, CollectPlan], Mapping] | None = None


def parse_stages(text: str) -> tuple[str, ...]:
    """'judge,normalize' -> ('normalize', 'judge'): known names only, run in pipeline order."""
    names = [s.strip() for s in text.split(",") if s.strip()]
    unknown = [s for s in names if s not in STAGES]
    if unknown or not names:
        raise UserError(f"unknown stage(s) {', '.join(unknown) or '(none)'}; choose from {', '.join(STAGES)}")
    return tuple(s for s in STAGES if s in names)


def describe(stage: str, report: object) -> str:
    """One line per stage report: its non-empty counters."""
    if hasattr(report, "summary"):
        return report.summary()
    parts = [f"{k} {v}" for k, v in asdict(report).items() if v not in (0, [], {}, None)]
    return f"{stage}: " + (", ".join(parts) if parts else "nothing to do")


def _judge_model(ws: Workspace) -> str | None:
    try:
        return PROVIDERS[resolve_provider(ws.providers.get("judge"))]["model"]
    except JevFatalError:
        return None  # an unknown provider: the judge stage reports it


def run_pipeline(
    paths: WorkspacePaths,
    ws: Workspace,
    opts: RunOptions,
    *,
    confirm: Callable[[str], bool],
    out: Callable[[str], None],
) -> str | None:
    """Run the stages; returns the run id (None for a collect dry run, which starts no run).
    Raises UserError when the run fails for a fixable reason."""
    plan = collectors = None
    if "collect" in opts.stages:
        if opts.raw_dir is not None:
            raise UserError("--raw can't be combined with the collect stage: collect writes its own raw folder")
        plan = plan_collect(ws, opts.mode, channels=opts.channels, brands=opts.brands)
        for line in plan.lines():
            out(line)
        if opts.dry_run:
            out("Dry run: no provider calls, nothing written; later stages skipped.")
            return None
        gated = plan.est_usd * HEADROOM
        threshold = ws.budgets.confirm_above_usd
        if plan.items and not opts.yes and gated > threshold:
            prompt = (f"Collect estimate ${gated:.4f} (x{HEADROOM:g} headroom) is above confirm_above_usd "
                      f"${threshold:.2f}. Continue?")
            if not confirm(prompt):
                raise UserError("collect not confirmed; nothing was collected (rerun with --yes to skip the question)")
        factory = opts.collector_factory or (lambda w, p: build_collectors(w, p))
        collectors = factory(ws, plan)
    resolved = load_packs(ws.packs) if "judge" in opts.stages else None
    manifest = {
        "stages": list(opts.stages),
        "pack_version": resolved.pack_version if resolved else None,
        "model": _judge_model(ws) if resolved else None,
        "providers": dict(ws.providers),
        "mode": opts.mode,
        "limit": opts.limit,
        "media_limit": opts.media_limit,
        "pages_limit": opts.pages_limit,
        "dry_run": opts.dry_run,
    }
    if plan is not None:
        manifest["collect"] = {"channels": opts.channels, "brands": opts.brands, "batches": len(plan.items),
                               "est_usd": round(plan.est_usd, 6), "ignore_canary": opts.ignore_canary}
    raw_dir = Path(opts.raw_dir) if opts.raw_dir is not None else paths.raw

    with database(paths.db) as conn:
        with transaction(conn):
            run_id = start_run(conn, ws.name, "competitor", manifest)
        out(f"Run {run_id}: {', '.join(opts.stages)}")
        status = "failed"
        try:
            for stage in opts.stages:
                if stage == "collect":
                    guard = SpendGuard(conn, run_id, ws, opts.mode)
                    report = collect(conn, ws, run_id, plan, ws_root=paths.root, collectors=collectors, guard=guard,
                                     ignore_canary=opts.ignore_canary, out=out)
                    out(report.summary())
                    for warning in [*report.warnings, *guard.warnings]:
                        out(f"warning: {warning}")
                    raw_dir = report.raw_dir
                elif stage == "normalize":
                    out(describe(stage, normalize(conn, ws, raw_dir, run_id, ws_root=paths.root)))
                    refresh_text_index(conn)  # keep `adsaudit search` in step with the new copy
                elif stage == "media":
                    out(describe(stage, fetch_media(conn, ws, run_id, ws_root=paths.root, limit=opts.media_limit)))
                elif stage == "pages":
                    report = fetch_pages(conn, ws, run_id, limit=opts.pages_limit)
                    for note in report.notes:
                        out(f"note: {note}")
                    out(report.summary())
                elif stage == "elements":
                    out(describe(stage, build_elements(conn, ws, run_id, ws_root=paths.root)))
                elif stage == "concepts":
                    out(describe(stage, build_concepts(conn)))
                else:
                    _judge(conn, ws, run_id, paths, opts, resolved, confirm, out)
            status = "succeeded"
        finally:
            with transaction(conn):
                finish_run(conn, run_id, status)
            out(f"Run {run_id} {status}.")
    return run_id


def _judge(conn, ws, run_id, paths, opts, resolved, confirm, out) -> None:
    kwargs = {"ws_root": paths.root, "mode": opts.mode, "limit": opts.limit, "resolved": resolved}
    plan = judge(conn, ws, run_id, dry_run=True, **kwargs)
    out(plan.summary())
    if opts.dry_run or not plan.requests:
        return
    gated = plan.est_usd * HEADROOM
    threshold = ws.budgets.confirm_above_usd
    if not opts.yes and gated > threshold:
        prompt = (
            f"Judge estimate ${gated:.4f} (x{HEADROOM:g} headroom, before cache hits) is above "
            f"confirm_above_usd ${threshold:.2f}. Continue?"
        )
        if not confirm(prompt):
            raise UserError(f"judge not confirmed; run {run_id} stopped before calling Jev (rerun with --yes to skip the question)")
    report = judge(conn, ws, run_id, **kwargs)
    out(report.summary())
    for warning in report.warnings:
        out(f"warning: {warning}")
    if report.stopped == "budget":
        raise UserError(
            f"judge stopped at the Jev spend cap; run {run_id} marked failed. Judgments so far are kept; "
            "raise budgets.per_run_usd.jev or rerun to continue."
        )


def requests_for_eval(conn: sqlite3.Connection, resolved: ResolvedPacks) -> Callable:
    """eval's request builder: the judge stage's requests for an element row. The hook's second
    step reuses the stored hook_candidate choice (skipped when there is none)."""

    def build(row) -> Iterable[tuple[dict, dict]]:
        for req in build_requests(row, resolved):
            if req.needs_hook_choice:
                stored = conn.execute(
                    "SELECT answer FROM judgments WHERE unit_id = ? AND element = ? AND question_id = ? "
                    "AND state_sha256 = ? ORDER BY judgment_id DESC LIMIT 1",
                    (req.unit_id, req.element, HOOK_CANDIDATE_ID, req.state_sha256),
                ).fetchone()
                choice = json.loads(stored["answer"]).get("choice") if stored else None
                if choice not in (req.candidates or {}):
                    continue
                req = req.with_hook_choice(choice)
            yield req.state, req.jev_questions()

    return build
