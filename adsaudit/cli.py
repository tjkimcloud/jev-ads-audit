"""Command line: `adsaudit [-w WORKSPACE] {init,status,estimate,export}`.

Exit codes: 0 ok, 1 internal failure (e.g. a migration could not be applied), 2 something the
user can fix (bad config, missing workspace, foreign database, bad arguments).
"""

from __future__ import annotations

import argparse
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

from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Workspace
from adsaudit.db.connection import MigrationError, database
from adsaudit.errors import UserError
from adsaudit.export.csv_export import export_csv
from adsaudit.ops.estimate import HEADROOM, estimate
from adsaudit.ops.status import build_status
from adsaudit.paths import WorkspacePaths, resolve_workspace

TEMPLATE_PACKAGE = "adsaudit.templates"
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
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    _say(out, f"Created {folder / 'workspace.yaml'}")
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="adsaudit", description="Competitor and own-account ad intelligence.")
    parser.add_argument(
        "-w", "--workspace", help="workspace folder (default: $ADSAUDIT_WORKSPACE)"
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p_init = sub.add_parser("init", help="create ./workspaces/NAME from a template")
    p_init.add_argument("name", metavar="NAME")
    p_init.add_argument("--template", metavar="PATH", help="workspace.yaml to copy (default: the bundled Acme example)")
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
