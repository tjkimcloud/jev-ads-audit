"""Export every workspace table to CSV for Excel and Google Sheets.

- One file per table, discovered from sqlite_master, so tables added by later migrations
  export without code changes.
- UTF-8 with BOM so Excel detects the encoding; header row; values as stored; NULL -> empty.
- Ad copy and error text are untrusted: string cells that a spreadsheet would read as a
  formula are prefixed with an apostrophe. Numbers are left alone.
- All tables are read inside one read transaction, so the files are a consistent snapshot.
"""

from __future__ import annotations

import csv
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9 _.-]")


def guard_cell(value: object) -> object:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        return "'" + value
    return value


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
        "ORDER BY name"
    )
    return [r[0] for r in rows]


def _new_folder(exports_root: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    exports_root.mkdir(parents=True, exist_ok=True)
    for n in range(1000):
        folder = exports_root / (stamp if n == 0 else f"{stamp}-{n}")
        try:
            folder.mkdir()
            return folder
        except FileExistsError:
            continue
    raise FileExistsError(f"too many exports in {exports_root} for {stamp}")


def export_csv(conn: sqlite3.Connection, exports_root: Path) -> Path:
    """Write <exports_root>/<UTC timestamp>/<table>.csv for every table. Returns the folder."""
    folder = _new_folder(Path(exports_root))
    conn.execute("BEGIN")  # deferred: the snapshot is taken at the first read below
    try:
        for table in _tables(conn):
            cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
            header = [d[0] for d in cur.description]
            filename = _UNSAFE_FILENAME.sub("_", table).lstrip(".") or "table"
            with (folder / f"{filename}.csv").open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow([guard_cell(h) for h in header])
                for row in cur:
                    writer.writerow([guard_cell(v) for v in row])
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")
    return folder
