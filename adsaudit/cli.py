"""Command line: `adsaudit [-w WORKSPACE] {init,status,estimate,resolve,collect,run,media,pages,import-csv,review,eval,search,
dashboard,brief-data,check-brief,export}`.

Exit codes: 0 ok, 1 internal failure (e.g. a migration could not be applied), 2 something the
user can fix (bad config, missing workspace, foreign database, bad arguments), 3 `search`
finished but is incomplete (more than 20% of its candidates could not be checked by Jev), 4
`check-brief` found violations.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import unicodedata
from importlib import resources
from pathlib import Path

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

from adsaudit.brief.check import EXIT_VIOLATIONS, check_file
from adsaudit.brief.data import brief_data
from adsaudit.config.loader import load_workspace
from adsaudit.config.resolve import resolve_ids
from adsaudit.config.schema import Workspace
from adsaudit.dashboard.build import COUNT_MODES, DEFAULT_MAX_IMAGES, build_dashboard
from adsaudit.db.connection import MigrationError, database, transaction
from adsaudit.errors import UserError
from adsaudit.export.csv_export import export_csv
from adsaudit.ops.estimate import HEADROOM, estimate
from adsaudit.ops.manifest import finish_run, start_run
from adsaudit.ops.status import build_status
from adsaudit.packs import HOOK_CANDIDATE_ID, load_packs
from adsaudit.paths import WorkspacePaths, resolve_workspace
from adsaudit.review.queue import FOCUS_QUESTIONS
from adsaudit.review.server import serve
from adsaudit.search.report import (
    ANGLE_KINDS,
    DISTRIBUTION_QUESTIONS,
    brand_text,
    failure_text,
    relevance_text,
    unused_text,
)
from adsaudit.search.run import SearchOptions, run_search
from adsaudit.sources.csv_import import csv_to_raw
from adsaudit.stages.concepts import build_concepts
from adsaudit.stages.eval import run_eval
from adsaudit.stages.runner import RunOptions, parse_stages, requests_for_eval, run_pipeline

TEMPLATE_PACKAGE = "adsaudit.templates"
SEARCH_INCOMPLETE = 3  # exit code: search finished, but too many candidates failed
DEMO_RAW = "demo_raw"  # synthetic Acme raw ads, a copy of examples/acme/raw
_WORKSPACE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
_TOP_LEVEL_NAME = re.compile(r"^name:.*$", re.M)
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_LINE_SEPARATORS = {" ", " "}


def _escape_char(c: str) -> str:
    n = ord(c)
    if n <= 0xFF:
        return f"\\x{n:02x}"
    if n <= 0xFFFF:
        return f"\\u{n:04x}"
    return f"\\U{n:08x}"


def _unsafe(c: str) -> bool:
    return bool(_CONTROL.match(c)) or c in _LINE_SEPARATORS or unicodedata.category(c) == "Cf"


def _safe(text: object) -> str:
    """Escape text so config or DB content can't drive or disguise itself in the terminal.

    Escaped: C0/C1 control characters and DEL (as \\xNN), Unicode format characters (category
    Cf: bidi overrides and isolates, zero-width characters, BOM, soft hyphen, tag characters)
    and U+2028/U+2029 line and paragraph separators (as \\xNN, \\uNNNN or \\UNNNNNNNN).
    """
    return "".join(_escape_char(c) if _unsafe(c) else c for c in str(text))


def _safe_lines(text: object) -> str:
    """_safe, but keeps line breaks (multi-line config error messages)."""
    return "\n".join(_safe(line) for line in str(text).split("\n"))


def _console() -> Console:
    # markup off: brand names and ad copy are untrusted and may contain [brackets].
    width = None if sys.stdout.isatty() else 120  # None: rich uses the terminal width
    return Console(width=width, markup=False, highlight=False, soft_wrap=True)


def _say(out: Console, text: str) -> None:
    out.print(_safe(text))


def _row(table: Table, *cells: object) -> None:
    table.add_row(*(_safe(c) for c in cells))


def _usd(x: float | None) -> str:
    return "n/a" if x is None else f"${x:.4f}"


def _load(args: argparse.Namespace) -> tuple[WorkspacePaths, Workspace]:
    paths = resolve_workspace(args.workspace)
    return paths, load_workspace(paths.root)


def _read_template(path: str | None) -> str:
    try:
        if path is None:
            return resources.files(TEMPLATE_PACKAGE).joinpath("workspace.yaml").read_text(encoding="utf-8")
        template = Path(path).expanduser()
        if not template.is_file():
            raise UserError(f"template {template} not found")
        return template.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise UserError(f"template {path} must be UTF-8 encoded") from None


def _copy_demo_raw(dest: Path) -> int:
    """Copy the packaged synthetic Acme raw ads into dest. Returns how many were copied."""
    source = resources.files(TEMPLATE_PACKAGE).joinpath(DEMO_RAW)
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for item in sorted(source.iterdir(), key=lambda p: p.name):
        if item.name.endswith(".json") and item.is_file():
            (dest / item.name).write_bytes(item.read_bytes())
            n += 1
    return n


def cmd_init(args: argparse.Namespace, out: Console) -> int:
    name = args.name
    if not _WORKSPACE_NAME.match(name):
        raise UserError(
            f"invalid workspace name {name!r}: use letters, digits, '-' and '_' (start with a letter or digit)"
        )
    if name.casefold() in _WINDOWS_RESERVED:
        raise UserError(f"invalid workspace name {name!r}: reserved device name on Windows")
    text = _read_template(args.template)
    # Rewrite only the top-level `name:` line so the template's comments survive. Quoted, so
    # names like 123 or true stay strings.
    text, found = _TOP_LEVEL_NAME.subn(f'name: "{name}"', text, count=1)
    if not found:
        text = f'name: "{name}"\n{text}'

    folder = Path.cwd() / "workspaces" / name
    if folder.exists():
        raise UserError(f"{folder} already exists; pick another name or edit that workspace")
    folder.parent.mkdir(parents=True, exist_ok=True)
    folder.mkdir()
    try:
        (folder / "workspace.yaml").write_text(text, encoding="utf-8")
        load_workspace(folder)
        demo_ads = _copy_demo_raw(WorkspacePaths(folder).raw) if args.demo else 0
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    _say(out, f"Created {folder / 'workspace.yaml'}")
    if demo_ads:
        _say(out, f"Copied {demo_ads} synthetic demo ads to {WorkspacePaths(folder).raw}")
    if demo_ads:
        _say(out, f"Next: `adsaudit -w {folder} run --stages normalize,elements,judge --dry-run`.")
    else:
        _say(out, f"Next: edit it, then run `adsaudit -w {folder} status`.")
    return 0


def _cost_line(provider: str, c: dict) -> str:
    line = f"{provider}: estimated {_usd(c['estimated'])}; "
    if c["reconciled_rows"]:
        return line + (
            f"reconciled {c['reconciled_rows']}/{c['total_rows']} rows: "
            f"actual {_usd(c['actual'])} vs estimated {_usd(c['reconciled_estimated'])}"
        )
    return line + "not reconciled"


def cmd_status(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    with database(paths.db) as conn:
        report = build_status(ws, conn)

    _say(out, f"Workspace: {report.workspace}")
    _say(out, f"Schema version: {report.schema_version or 'none'}")
    _say(out, f"Database: {paths.db}")

    channels = [c.value for c in ws.channels]
    ids = Table(title="Advertiser IDs")
    ids.add_column("Brand")
    for ch in channels:
        ids.add_column(_safe(ch))
    for brand, per_channel in report.id_verification.items():
        _row(ids, brand, *(per_channel[ch] for ch in channels))
    out.print(ids)

    if report.runs:
        runs = Table(title="Recent runs")
        for col in ("Run", "Kind", "Status", "Started", "Finished"):
            runs.add_column(col)
        for r in report.runs:
            _row(runs, r["run_id"], r["kind"], r["status"], r["started_at"], r["finished_at"] or "-")
        out.print(runs)
    else:
        out.print("No runs yet.")

    if report.failures:
        _say(out, "Failures: " + ", ".join(f"{k} {v}" for k, v in report.failures.items()))
    else:
        out.print("Failures: none")

    if report.costs:
        out.print("Costs:")
        for provider, c in report.costs.items():
            _say(out, "  " + _cost_line(provider, c))
    else:
        out.print("Costs: none recorded")
    return 0


def cmd_estimate(args: argparse.Namespace, out: Console) -> int:
    _, ws = _load(args)
    mode = "pilot" if args.pilot else "full"
    est = estimate(ws, mode)  # EstimateConfigError is a UserError

    table = Table(title=_safe(f"{mode.capitalize()} estimate for {ws.name}"))
    for col in ("Provider", "Stage", "Key", "Units", "Unit", "USD", "Price basis"):
        table.add_column(col, justify="right" if col in ("Units", "USD") else "left")
    for i in est.items:
        _row(table, i.provider, i.stage, i.key, f"{i.units:,d}", i.unit, f"{i.usd:.4f}", i.basis)
    out.print(table)

    _say(out, f"Total (raw) ${est.total_usd:.4f}")
    _say(out, f"Gated total (×{HEADROOM:g} headroom) ${est.gated_total_usd:.4f}")
    _say(out, "Ads by channel: " + ", ".join(f"{ch} {n}" for ch, n in est.ads_by_channel.items()))
    for note in est.assumptions_used:
        _say(out, f"Assumption: {note}")
    for channel, names in est.brands_without_ids.items():
        _say(out, f"No {channel} ID (not counted): {', '.join(names)}")
    for provider in est.uncapped:
        _say(out, f"warning: no per-run cap: {provider}")
    for key in est.unknown_budget_keys:
        _say(out, f"warning: budget key matches no provider: {key} (typo?)")
    for provider, (padded, cap) in est.over_budget.items():
        _say(out, f"Over budget: {provider} ${padded:.4f} > cap ${cap:.2f}; a run would stop here")
    if est.needs_confirmation:
        _say(out, 
            f"Gated total is above confirm_above_usd (${ws.budgets.confirm_above_usd:.2f}): "
            "a run will ask for confirmation before spending."
        )
    return 0


def cmd_export(args: argparse.Namespace, out: Console) -> int:
    paths, _ = _load(args)
    if not paths.db.is_file():
        raise UserError(f"no database yet at {paths.db}; run a command that records data first")
    with database(paths.db) as conn:
        folder = export_csv(conn, paths.root / "exports")
    _say(out, str(folder))
    return 0


def _ask(prompt: str) -> bool:
    """Yes/no on the terminal; anything but y/yes (or no terminal at all) is a no."""
    try:
        return input(_safe(prompt) + " [y/N] ").strip().lower() in ("y", "yes")
    except (EOFError, OSError):
        return False


def cmd_run(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    opts = RunOptions(
        stages=parse_stages(args.stages),
        raw_dir=Path(args.raw).expanduser() if args.raw else None,
        mode=args.mode,
        limit=args.limit,
        dry_run=args.dry_run,
        yes=args.yes,
        channels=args.channels,
        brands=args.brands,
        ignore_canary=args.ignore_canary,
    )
    run_pipeline(paths, ws, opts, confirm=_ask, out=lambda line: _say(out, line))
    return 0


COLLECT_STAGES = ("collect", "normalize", "media")


def cmd_collect(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    opts = RunOptions(
        stages=COLLECT_STAGES,
        mode=args.mode,
        dry_run=args.dry_run,
        yes=args.yes,
        channels=args.channels,
        brands=args.brands,
        ignore_canary=args.ignore_canary,
    )
    run_pipeline(paths, ws, opts, confirm=_ask, out=lambda line: _say(out, line))
    return 0


def cmd_resolve(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    resolve_ids(paths.root, ws, ask=_ask, out=lambda line: _say(out, line),
                brands=args.brands, channels=args.channels, all_ids=args.all)
    return 0


def cmd_concepts(args: argparse.Namespace, out: Console) -> int:
    paths, _ = _load(args)
    with database(paths.db) as conn:
        report = build_concepts(conn)
    for line in report.lines():
        _say(out, line)
    return 0


def cmd_media(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    opts = RunOptions(stages=("media",), media_limit=args.limit)
    run_pipeline(paths, ws, opts, confirm=_ask, out=lambda line: _say(out, line))
    return 0


def cmd_pages(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    opts = RunOptions(stages=("pages",), pages_limit=args.limit)
    run_pipeline(paths, ws, opts, confirm=_ask, out=lambda line: _say(out, line))
    return 0


def cmd_import_csv(args: argparse.Namespace, out: Console) -> int:
    paths, _ = _load(args)
    out_dir = Path(args.out).expanduser() if args.out else paths.raw
    n = csv_to_raw(Path(args.file).expanduser(), args.platform, out_dir)
    _say(out, f"Wrote {n} ad{'s' if n != 1 else ''} to {out_dir}")
    _say(out, f"Next: adsaudit -w {paths.root} run --stages normalize" + (f" --raw {out_dir}" if args.out else ""))
    return 0


def _question_texts(names: list[str]) -> dict[str, dict]:
    """Question id -> {instructions, criteria} for the review page."""
    resolved = load_packs(names)
    texts = {
        qid: {"instructions": q.instructions, "criteria": q.jev().get("criteria")}
        for questions in resolved.elements.values()
        for qid, q in questions.items()
    }
    if resolved.hook_candidate is not None:
        texts[HOOK_CANDIDATE_ID] = {"instructions": resolved.hook_candidate.instructions, "criteria": None}
    return texts


def cmd_review(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    texts = _question_texts(ws.packs)
    only = list(FOCUS_QUESTIONS) if args.focus else args.questions
    if only is not None:
        known = set(texts) | {qid.split(".", 1)[0] for qid in texts}
        if unknown := [q for q in only if q not in known]:
            flag = "--focus" if args.focus else "--questions"
            raise UserError(f"unknown question ids for {flag} (not in this workspace's packs): {', '.join(unknown)}")
    serve(
        paths.root, ws,
        reviewer=args.reviewer,
        open_browser=not args.no_browser,
        questions=texts,
        mode=args.mode,
        only_questions=only,
        max_ads=args.ads,
        out=lambda line: _say(out, line),
    )
    return 0


def cmd_eval(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    resolved = load_packs(ws.packs) if args.repeat else None
    with database(paths.db) as conn:
        manifest = {"repeat": args.repeat, "pack_version": resolved.pack_version if resolved else None}
        with transaction(conn):
            run_id = start_run(conn, ws.name, "eval", manifest)
        status = "failed"
        try:
            report = run_eval(
                conn, ws, run_id,
                repeat=args.repeat,
                confirm=args.yes,
                ws_root=paths.root,
                requests_for=requests_for_eval(conn, resolved) if resolved else None,
            )
            status = "succeeded"
        finally:
            with transaction(conn):
                finish_run(conn, run_id, status)
    for line in report.summary_lines():
        _say(out, line)
    return 0


def cmd_search(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    opts = SearchOptions(
        query=args.query,
        brand=args.brand,
        platform=args.platform,
        limit=args.limit,
        min_relevance=args.min_relevance,
        competitors_only=args.competitors_only,
        no_jev=args.no_jev,
        yes=args.yes,
        count=args.count,
    )
    result = run_search(paths, ws, opts, confirm=_ask, out=lambda line: _say(out, line))

    _say(out, f"Search {result.query!r}: {result.mode_text}. Filters: {result.filters_text}.")
    if result.shown:
        table = Table(title=_safe(f"Matches (showing {len(result.shown)} of {len(result.matches)})"))
        for col in ("#", "Brand", "Platform", "Relevance", "Role", "Hook", "Offer", "Link"):
            table.add_column(col, justify="right" if col in ("#", "Relevance") else "left")
        for m in result.shown:
            _row(table, m.rank, brand_text(m), m.unit.platform, relevance_text(m), m.role or "-", m.hook,
                 m.angle("offer_type"), m.unit.link)
        out.print(table)
    else:
        out.print("No matching ads.")
        if result.closest:
            closest = Table(title="Closest ads (below the threshold)")
            for col in ("#", "Brand", "Platform", "Relevance", "Role", "Hook", "Link"):
                closest.add_column(col, justify="right" if col in ("#", "Relevance") else "left")
            for m in result.closest:
                _row(closest, m.rank, brand_text(m), m.unit.platform, relevance_text(m), m.role or "-", m.hook,
                     m.unit.link)
            out.print(closest)

    s = result.summary
    out.print("Angle summary")
    _say(out, f"  Matches by brand ({s.unit_label}): " + (", ".join(f"{b} {n}" for b, n in s.by_brand) or "none"))
    _say(out, f"  Competitor matches: {s.competitor_matches} {s.unit_label} ({s.judged_competitor_matches} judged)")
    for qid in DISTRIBUTION_QUESTIONS:
        _say(out, f"  {qid}: " + (", ".join(f"{v} {n}" for v, n in s.distributions[qid]) or "no data"))
    for kind in ANGLE_KINDS:
        _say(out, f"  Unused {kind}s: {unused_text(s.unused[kind])}")
    _say(out, f"Cost ${result.cost_usd:.4f} ({result.calls} calls, {result.cache_hits} cache hits)")
    _say(out, f"Report: {result.md_path}")
    _say(out, f"CSV: {result.csv_path}")
    if result.incomplete:
        _say(out, f"warning: {failure_text(result)}")
        return SEARCH_INCOMPLETE
    return 0


def cmd_dashboard(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    target = Path(args.out).expanduser().resolve() if args.out else None
    path = build_dashboard(paths, ws, out=target, max_images=args.max_images, count=args.count)
    _say(out, str(path))
    return 0


def cmd_brief_data(args: argparse.Namespace, out: Console) -> int:
    paths, ws = _load(args)
    data = brief_data(paths, ws, brand=args.brand, count=args.count)
    text = json.dumps(data, ensure_ascii=True, indent=1) + "\n"
    if args.out:
        target = Path(args.out).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        _say(out, str(target))
    else:
        sys.stdout.write(text)  # raw JSON (ASCII only), not through rich
    return 0


def cmd_check_brief(args: argparse.Namespace, out: Console) -> int:
    violations = check_file(Path(args.file).expanduser(), Path(args.data).expanduser())
    for v in violations:
        _say(out, str(v))
    _say(out, f"{len(violations)} violation{'' if len(violations) == 1 else 's'}")
    return EXIT_VIOLATIONS if violations else 0


def _relevance(text: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None


def _id_list(text: str) -> list[str]:
    ids = [part.strip() for part in text.split(",") if part.strip()]
    if not ids:
        raise argparse.ArgumentTypeError("give at least one question id, comma-separated")
    return ids


def _name_list(text: str) -> list[str]:
    names = [part.strip() for part in text.split(",") if part.strip()]
    if not names:
        raise argparse.ArgumentTypeError("give at least one name, comma-separated")
    return names


def _collect_filters(p: argparse.ArgumentParser) -> None:
    p.add_argument("--channels", type=_name_list, metavar="LIST", help="collect only these channels (comma-separated)")
    p.add_argument("--brands", type=_name_list, metavar="LIST", help="collect only these brands (comma-separated)")
    p.add_argument("--ignore-canary", action="store_true",
                   help="carry on when the canary sees key fields suddenly empty (reported as a warning)")


def _non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return value


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adsaudit", description="Competitor and own-account ad intelligence.")
    parser.add_argument(
        "-w", "--workspace", help="workspace folder (default: $ADSAUDIT_WORKSPACE)"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_init = sub.add_parser("init", help="create ./workspaces/NAME from a template")
    p_init.add_argument("name", metavar="NAME")
    p_init.add_argument("--template", metavar="PATH", help="workspace.yaml to copy (default: the bundled Acme example)")
    p_init.add_argument(
        "--demo", action="store_true", help="also copy the synthetic Acme demo ads into the workspace's raw/ folder"
    )
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser(
        "status",
        help="schema, runs, failures, costs and advertiser-ID checks (creates audit.db if missing)",
        description="Show the workspace's schema version, recent runs, failures, costs and advertiser-ID "
        "verification. Creates and migrates the workspace's audit.db if it doesn't exist yet.",
    )
    p_status.set_defaults(func=cmd_status)

    p_est = sub.add_parser("estimate", help="pre-run cost estimate against the workspace budgets")
    p_est.add_argument("--pilot", action="store_true", help="estimate the pilot sample instead of a full run")
    p_est.set_defaults(func=cmd_estimate)

    p_resolve = sub.add_parser(
        "resolve",
        help="confirm advertiser IDs by eye and mark them verified in workspace.yaml",
        description="For each unverified advertiser ID, print its public ad library page, ask whether those are "
        "the brand's ads, and write verified: true into workspace.yaml (comments and layout are kept). Only "
        "verified IDs are collected.",
    )
    p_resolve.add_argument("--brands", type=_name_list, metavar="LIST", help="only these brands")
    p_resolve.add_argument("--channels", type=_name_list, metavar="LIST", help="only these channels")
    p_resolve.add_argument("--all", action="store_true", help="also show IDs that are already verified")
    p_resolve.set_defaults(func=cmd_resolve)

    p_collect = sub.add_parser(
        "collect",
        help="collect ads from the ad libraries (paid), then normalize them and fetch their images",
        description="Collect each brand's ads from the LinkedIn, Meta and Google ad libraries through the "
        "configured providers (Apify; needs APIFY_TOKEN), for verified advertiser IDs only, up to the "
        "workspace's sample per brand. Prints the plan and estimate first and asks when it is above "
        "budgets.confirm_above_usd (--yes skips the question). Raw records go to <workspace>/raw/<run_id>/; "
        "then the normalize and media stages run on them. --dry-run shows the plan without any provider call.",
    )
    p_collect.add_argument("--mode", choices=("pilot", "full"), default="pilot", help="sample size (default: pilot)")
    p_collect.add_argument("--dry-run", action="store_true", help="show the plan and estimate; call nothing")
    p_collect.add_argument("--yes", action="store_true", help="don't ask before spending")
    _collect_filters(p_collect)
    p_collect.set_defaults(func=cmd_collect)

    p_run = sub.add_parser(
        "run",
        help="run pipeline stages (collect, normalize, media, pages, elements, concepts, judge) under one recorded run",
        description="Run the given stages in pipeline order under one run. Before judge, shows the Jev "
        "estimate and asks for confirmation when it is above budgets.confirm_above_usd (skip with --yes). "
        "--dry-run still runs normalize, media, pages and elements (free; media downloads ad images and pages "
        "fetches landing pages) but only "
        "plans judge: no Jev calls.",
    )
    p_run.add_argument(
        "--stages", required=True, metavar="LIST", help="comma-separated: collect,normalize,media,pages,elements,concepts,judge"
    )
    p_run.add_argument("--raw", metavar="DIR", help="folder of raw JSON records (default: <workspace>/raw)")
    p_run.add_argument("--mode", choices=("pilot", "full"), default="pilot", help="spend-guard mode (default: pilot)")
    p_run.add_argument("--limit", type=_positive_int, metavar="N", help="judge at most N creative units")
    p_run.add_argument("--dry-run", action="store_true", help="plan and estimate judge without calling Jev")
    p_run.add_argument("--yes", action="store_true", help="don't ask before spending")
    _collect_filters(p_run)
    p_run.set_defaults(func=cmd_run)

    p_media = sub.add_parser(
        "media",
        help="download current ad images and prepare them for Jev (the media stage on its own)",
        description="Download each current image asset (image, carousel card, document page, logo, video "
        "poster) and store a Jev-ready JPEG and a thumbnail under <workspace>/media. Polite: one request "
        "per second per host, public addresses only. Already prepared assets are skipped. Same as "
        "`run --stages media`.",
    )
    p_media.add_argument("--limit", type=_positive_int, metavar="N", help="download at most N images")
    p_media.set_defaults(func=cmd_media)

    p_pages = sub.add_parser(
        "pages",
        help="fetch the current ads' landing pages and link ads to them (the pages stage on its own)",
        description="Fetch each distinct cleaned landing-page URL of the current ads once per run (plain HTTP, "
        "no key, no rendering; public addresses only, one request per second per host, 5 MB and 20 s per page), "
        "extract its blocks (title, h1, hero, CTAs, forms, proof, pricing, tracking tags) and link every ad to "
        "its page. Lead-gen form ads get no fetch. Blocked, gated, 404 and failed pages are recorded with their "
        "status, which makes the ad-page match unassessable. Same as `run --stages pages`.",
    )
    p_pages.add_argument("--limit", type=_positive_int, metavar="N", help="fetch at most N pages")
    p_pages.set_defaults(func=cmd_pages)

    p_concepts = sub.add_parser(
        "concepts",
        help="group repeated creatives into concepts (the concepts stage on its own)",
        description="Group the current variants of each brand + platform whose copy is identical or nearly "
        "identical (and, when both have images, whose images match) into concepts, so reports count a "
        "repeated creative once. Free, no network. Rebuilt in full each time. Same as `run --stages concepts`.",
    )
    p_concepts.set_defaults(func=cmd_concepts)

    p_csv = sub.add_parser(
        "import-csv",
        help="turn a CSV export of ads into raw records for normalize",
        description="Convert a CSV (one row per ad variant) into raw JSON records, one file per ad.",
    )
    p_csv.add_argument("file", metavar="FILE")
    p_csv.add_argument("--platform", required=True, help="linkedin, meta, google or chatgpt")
    p_csv.add_argument("--out", metavar="DIR", help="where to write the records (default: <workspace>/raw)")
    p_csv.set_defaults(func=cmd_import_csv)

    p_review = sub.add_parser(
        "review",
        help="open the local review page to confirm or correct judgments",
        description="Serve the review page on 127.0.0.1 until Ctrl-C. Reviews are written to the workspace.",
    )
    p_review.add_argument("--reviewer", metavar="NAME", help="your name on the reviews (default: digest_owner)")
    p_review.add_argument("--no-browser", action="store_true", help="print the URL instead of opening a browser")
    p_review.add_argument(
        "--mode", choices=("ads", "cards"), default="ads",
        help="ads: one ad per screen with all its answers (default); cards: one answer per screen",
    )
    which = p_review.add_mutually_exclusive_group()
    which.add_argument("--questions", type=_id_list, metavar="IDS", help="review only these question ids (comma-separated)")
    which.add_argument("--focus", action="store_true", help="review only: " + ", ".join(FOCUS_QUESTIONS))
    p_review.add_argument("--ads", type=_positive_int, metavar="N", help="at most N ads this session, spread across brands")
    p_review.set_defaults(func=cmd_review)

    p_eval = sub.add_parser(
        "eval",
        help="agreement and calibration of judgments against reviews",
        description="Write reports/eval-<run>.md: per-question agreement with reviewers and calibration. "
        "--repeat N also re-asks Jev about N random units (real calls, bypassing the cache; needs --yes).",
    )
    p_eval.add_argument("--repeat", type=int, default=0, metavar="N", help="re-judge N units to measure repeatability")
    p_eval.add_argument("--yes", action="store_true", help="confirm the paid calls --repeat makes")
    p_eval.set_defaults(func=cmd_eval)

    p_search = sub.add_parser(
        "search",
        help="find competitor ads that use or are about a topic, with their angles",
        description="Find the ads that use or are about QUERY (synonyms and paraphrases included: Jev checks "
        "each candidate) and summarize their angles: what's crowded and which promises and pains no "
        "competitor uses. Writes reports/search-<query>-<UTC time>.md and .csv. Repeat searches are "
        "answered from the cache for free. Asks before spending above budgets.confirm_above_usd (skip with --yes). "
        "Exits 3 when more than 20% of the candidates could not be checked (the result is incomplete).",
    )
    p_search.add_argument("query", metavar="QUERY", help='the topic, e.g. "credit limits"')
    p_search.add_argument("--brand", metavar="NAME", help="only this brand's ads")
    p_search.add_argument("--platform", metavar="P", help="only this platform (linkedin, meta, google, chatgpt)")
    p_search.add_argument("--limit", type=_positive_int, default=20, metavar="N", help="show the top N matches (default 20)")
    p_search.add_argument(
        "--min-relevance", type=_relevance, default=0.5, metavar="X",
        help="lowest Jev relevance (0-1) that counts as a match (default 0.5)",
    )
    p_search.add_argument("--competitors-only", action="store_true", help="leave out the subject brand's own ads")
    p_search.add_argument("--no-jev", action="store_true", help="keyword matching only: free, works offline")
    p_search.add_argument("--yes", action="store_true", help="don't ask before spending")
    p_search.add_argument(
        "--count", choices=COUNT_MODES, default="concepts",
        help="angle summary counts: concepts (a creative repeated under several records counts once, default) "
        "or variants",
    )
    p_search.set_defaults(func=cmd_search)

    p_dash = sub.add_parser(
        "dashboard",
        help="build one offline HTML dashboard of competitor strategy",
        description="Write a self-contained HTML file (no server, no network requests) with competitor "
        "profiles, a brand x pain/promise market map, a filterable ad gallery and past searches, from current "
        "ads and judgments (reviewed corrections win). Default: <workspace>/reports/dashboard-<UTC time>.html. "
        "Prints the path.",
    )
    p_dash.add_argument("--out", metavar="PATH", help="write the HTML here instead")
    p_dash.add_argument(
        "--max-images", type=_non_negative_int, default=DEFAULT_MAX_IMAGES, metavar="N",
        help=f"embed at most N thumbnails (default {DEFAULT_MAX_IMAGES}); the rest show 'image not embedded'",
    )
    p_dash.add_argument(
        "--count", choices=COUNT_MODES, default="concepts",
        help="concepts: a creative repeated under several records counts once (default, see `concepts`); "
        "variants: every current variant counts",
    )
    p_dash.set_defaults(func=cmd_dashboard)

    p_bd = sub.add_parser(
        "brief-data",
        help="print the JSON facts a written brief may use",
        description="Print (or write with --out) one JSON document with exactly the numbers a written "
        "competitor brief may use, each with a stable fact_id, plus example ads (ad text marked untrusted), "
        "open and crowded market angles, sample-size flags and review coverage. Same counting as `dashboard`.",
    )
    p_bd.add_argument("--brand", metavar="NAME", help="only this brand's profile (the market stays whole)")
    p_bd.add_argument("--count", choices=COUNT_MODES, default="concepts", help="concepts (default) or variants")
    p_bd.add_argument("--out", metavar="FILE", help="write the JSON here and print the path")
    p_bd.set_defaults(func=cmd_brief_data)

    p_cb = sub.add_parser(
        "check-brief",
        help="check a written brief against brief-data (exit 4 on violations)",
        description="Check every number, cited fact_id and cited ad id in a markdown brief against a "
        "brief-data JSON file, and that claims from cells with n below 5 say 'directional'. Prints one "
        "line per violation; exits 0 when clean, 4 when there are violations.",
    )
    p_cb.add_argument("file", metavar="FILE.md")
    p_cb.add_argument("--data", required=True, metavar="DATA.json", help="output of brief-data")
    p_cb.set_defaults(func=cmd_check_brief)

    p_export = sub.add_parser(
        "export",
        help="export every workspace table",
        description="Write every workspace table to <workspace>/exports/<UTC timestamp>/<table>.csv "
        "(UTF-8 with BOM, header row, empty cell for NULL). Text that a spreadsheet would run as a formula "
        "is prefixed with an apostrophe, which some apps show. Spreadsheet apps may reformat "
        "numeric-looking text such as long platform IDs; import those columns as text.",
    )
    p_export.add_argument("--csv", action="store_true", required=True, help="write one CSV per table")
    p_export.set_defaults(func=cmd_export)
    return parser


def _fail(message: object) -> None:
    print(f"error: {_safe_lines(message)}", file=sys.stderr)


def _os_error_message(e: OSError) -> str:
    if e.strerror and e.filename is not None:
        return f"{e.strerror}: {os.fsdecode(e.filename)}"
    return e.strerror or str(e)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Only the current directory's .env: never walk up into some parent project's secrets.
    load_dotenv(Path.cwd() / ".env")
    try:
        return args.func(args, _console())
    except UserError as e:
        _fail(str(e))
        return 2
    except OSError as e:
        _fail(_os_error_message(e))
        return 2
    except MigrationError as e:
        _fail(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
