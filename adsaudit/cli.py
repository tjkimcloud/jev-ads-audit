"""Command line: `adsaudit [-w WORKSPACE] {init,status,estimate,export}`.

Exit codes: 0 ok, 1 internal failure (e.g. a migration could not be applied), 2 something the
user can fix (bad config, missing workspace, foreign database, bad arguments).
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table

import adsaudit
from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Workspace
from adsaudit.db.connection import MigrationError, database
from adsaudit.errors import UserError
from adsaudit.export.csv_export import export_csv
from adsaudit.ops.estimate import HEADROOM, estimate
from adsaudit.ops.status import build_status
from adsaudit.paths import WorkspacePaths, resolve_workspace

DEFAULT_TEMPLATE = Path(adsaudit.__file__).resolve().parent.parent / "examples" / "acme" / "workspace.yaml"
_WORKSPACE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def _console() -> Console:
    # markup off: brand names and ad copy are untrusted and may contain [brackets].
    return Console(width=120, markup=False, highlight=False, soft_wrap=True)


def _usd(x: float | None) -> str:
    return "n/a" if x is None else f"${x:.4f}"


def _load(args: argparse.Namespace) -> tuple[WorkspacePaths, Workspace]:
    paths = resolve_workspace(args.workspace)
    return paths, load_workspace(paths.root)


def cmd_init(args: argparse.Namespace, out: Console) -> int:
    name = args.name
    if not _WORKSPACE_NAME.match(name):
        raise UserError(
            f"invalid workspace name {name!r}: use letters, digits, '-' and '_' (start with a letter or digit)"
        )
    template = Path(args.template).expanduser() if args.template else DEFAULT_TEMPLATE
    if not template.is_file():
        raise UserError(f"template {template} not found")
    folder = Path.cwd() / "workspaces" / name
    if folder.exists():
        raise UserError(f"{folder} already exists; pick another name or edit that workspace")
    folder.mkdir(parents=True)
    shutil.copyfile(template, folder / "workspace.yaml")
    out.print(f"Created {folder / 'workspace.yaml'}")
    out.print(f"Next: edit it, then run `adsaudit -w {folder} status`.")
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

    out.print(f"Workspace: {report.workspace}")
    out.print(f"Schema version: {report.schema_version or 'none'}")
    out.print(f"Database: {paths.db}")

    channels = [c.value for c in ws.channels]
    ids = Table(title="Advertiser IDs")
    ids.add_column("Brand")
    for ch in channels:
        ids.add_column(ch)
    for brand, per_channel in report.id_verification.items():
        ids.add_row(brand, *(per_channel[ch] for ch in channels))
    out.print(ids)

    if report.runs:
        runs = Table(title="Recent runs")
        for col in ("Run", "Kind", "Status", "Started", "Finished"):
            runs.add_column(col)
        for r in report.runs:
            runs.add_row(r["run_id"], r["kind"], r["status"], r["started_at"], r["finished_at"] or "-")
        out.print(runs)
    else:
        out.print("No runs yet.")

    if report.failures:
        out.print("Failures: " + ", ".join(f"{k} {v}" for k, v in report.failures.items()))
    else:
        out.print("Failures: none")

    if report.costs:
        out.print("Costs:")
        for provider, c in report.costs.items():
            out.print("  " + _cost_line(provider, c))
    else:
        out.print("Costs: none recorded")
    return 0


def cmd_estimate(args: argparse.Namespace, out: Console) -> int:
    _, ws = _load(args)
    mode = "pilot" if args.pilot else "full"
    try:
        est = estimate(ws, mode)
    except ValueError as e:
        raise UserError(str(e)) from None

    table = Table(title=f"{mode.capitalize()} estimate for {ws.name}")
    for col in ("Provider", "Stage", "Key", "Units", "Unit", "USD", "Price basis"):
        table.add_column(col, justify="right" if col in ("Units", "USD") else "left")
    for i in est.items:
        table.add_row(i.provider, i.stage, i.key, f"{i.units:,d}", i.unit, f"{i.usd:.4f}", i.basis)
    out.print(table)

    out.print(f"Total (raw) ${est.total_usd:.4f}")
    out.print(f"Gated total (×{HEADROOM:g} headroom) ${est.gated_total_usd:.4f}")
    out.print("Ads by channel: " + ", ".join(f"{ch} {n}" for ch, n in est.ads_by_channel.items()))
    for note in est.assumptions_used:
        out.print(f"Assumption: {note}")
    for provider in est.uncapped:
        out.print(f"warning: no per-run cap: {provider}")
    for key in est.unknown_budget_keys:
        out.print(f"warning: budget key matches no provider: {key} (typo?)")
    for provider, (padded, cap) in est.over_budget.items():
        out.print(f"Over budget: {provider} ${padded:.4f} > cap ${cap:.2f}; a run would stop here")
    if est.needs_confirmation:
        out.print(
            f"Gated total is above confirm_above_usd (${ws.budgets.confirm_above_usd:.2f}): "
            "a run will ask for confirmation before spending."
        )
    return 0


def cmd_export(args: argparse.Namespace, out: Console) -> int:
    paths, _ = _load(args)
    with database(paths.db) as conn:
        folder = export_csv(conn, paths.root / "exports")
    out.print(str(folder))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adsaudit", description="Competitor and own-account ad intelligence.")
    parser.add_argument(
        "-w", "--workspace", help="workspace folder (default: $ADSAUDIT_WORKSPACE)"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_init = sub.add_parser("init", help="create ./workspaces/NAME from a template")
    p_init.add_argument("name", metavar="NAME")
    p_init.add_argument("--template", metavar="PATH", help="workspace.yaml to copy (default: the Acme example)")
    p_init.set_defaults(func=cmd_init)

    p_status = sub.add_parser("status", help="schema, runs, failures, costs and advertiser-ID checks")
    p_status.set_defaults(func=cmd_status)

    p_est = sub.add_parser("estimate", help="pre-run cost estimate against the workspace budgets")
    p_est.add_argument("--pilot", action="store_true", help="estimate the pilot sample instead of a full run")
    p_est.set_defaults(func=cmd_estimate)

    p_export = sub.add_parser("export", help="export every workspace table")
    p_export.add_argument("--csv", action="store_true", required=True, help="write one CSV per table")
    p_export.set_defaults(func=cmd_export)
    return parser


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    # Only the current directory's .env: never walk up into some parent project's secrets.
    load_dotenv(Path.cwd() / ".env")
    try:
        return args.func(args, _console())
    except UserError as e:
        _fail(str(e))
        return 2
    except MigrationError as e:
        _fail(str(e))
        return 1


if __name__ == "__main__":
    sys.exit(main())
