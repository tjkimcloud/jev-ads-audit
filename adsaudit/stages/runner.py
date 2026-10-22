"""Run the pipeline stages in order under one run, with a cost gate before judge.

`run_pipeline` starts a `competitor` run whose manifest records the stages, the pack version, the
Jev model and the providers map, then runs the requested stages in STAGES order:

  normalize  raw JSON files in `raw_dir` -> advertisers, ads, variants, assets (then the search
             text index is rebuilt, see adsaudit.search.index)
  media      current image assets -> downloaded, prepared for Jev, stored under <workspace>/media
             (network: fetches ad images; `media_limit` caps the downloads)
  elements   current variants -> element rows
  concepts   current variants -> concepts (repeated creatives grouped; see adsaudit.stages.concepts)
  judge      pending elements -> Jev judgments

Before judge it plans a dry run and reports the estimate. If the estimate, padded by HEADROOM,
is above `budgets.confirm_above_usd`, it asks `confirm(prompt)` first (skipped with yes=True);
a "no" stops the run. With dry_run=True, judge only plans (normalize, media and elements are
free, so they still run, as do concepts; media does use the network). The run finishes as succeeded, or failed on any error, a declined
confirmation, or the Jev spend cap.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from adsaudit.config.schema import Workspace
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

STAGES = ("normalize", "media", "elements", "concepts", "judge")


@dataclass(frozen=True)
class RunOptions:
    stages: tuple[str, ...]
    raw_dir: Path | None = None  # default: <workspace>/raw
    mode: str = "pilot"
    limit: int | None = None
    dry_run: bool = False
    yes: bool = False
    media_limit: int | None = None  # download at most N images in the media stage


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
) -> str:
    """Run the stages; returns the run id. Raises UserError when the run fails for a fixable reason."""
    resolved = load_packs(ws.packs) if "judge" in opts.stages else None
    manifest = {
        "stages": list(opts.stages),
        "pack_version": resolved.pack_version if resolved else None,
        "model": _judge_model(ws) if resolved else None,
        "providers": dict(ws.providers),
        "mode": opts.mode,
        "limit": opts.limit,
        "media_limit": opts.media_limit,
        "dry_run": opts.dry_run,
    }
    raw_dir = Path(opts.raw_dir) if opts.raw_dir is not None else paths.raw

    with database(paths.db) as conn:
        with transaction(conn):
            run_id = start_run(conn, ws.name, "competitor", manifest)
        out(f"Run {run_id}: {', '.join(opts.stages)}")
        status = "failed"
        try:
            for stage in opts.stages:
                if stage == "normalize":
                    out(describe(stage, normalize(conn, ws, raw_dir, run_id, ws_root=paths.root)))
                    refresh_text_index(conn)  # keep `adsaudit search` in step with the new copy
                elif stage == "media":
                    out(describe(stage, fetch_media(conn, ws, run_id, ws_root=paths.root, limit=opts.media_limit)))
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
