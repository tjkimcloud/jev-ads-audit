"""Export every workspace table to CSV for Excel and Google Sheets.

- One file per table, discovered from sqlite_master, so tables added by later migrations
  export without code changes. Full-text indexes (virtual tables and their shadow tables) are
  skipped: they only copy text that other tables already hold.
- UTF-8 with BOM so Excel detects the encoding; header row; values as stored; NULL -> empty.
- Ad copy and error text are untrusted: string cells that a spreadsheet would read as a
  formula are prefixed with an apostrophe. Numbers are left alone.
- All tables are read inside one read transaction, so the files are a consistent snapshot.
- Table names are made filename-safe; names that then collide (ignoring case, as macOS and
  Windows do) get a -N suffix. A failed export removes its partial folder.

Spreadsheet caveats: a guarded cell shows its leading apostrophe in some apps. Numeric-looking
text such as long platform IDs may be reformatted by the app on open (scientific notation,
lost leading zeros); import the column as text when the exact value matters.
"""

from __future__ import annotations

import csv
import re
import shutil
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
    """Every table except SQLite's own and full-text indexes (virtual tables and their shadow
    tables): those hold a rebuildable copy of text exported elsewhere."""
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
        "ORDER BY name"
    ).fetchall()
    virtual = [r[0] for r in rows if (r[1] or "").upper().startswith("CREATE VIRTUAL TABLE")]
    return [
        r[0] for r in rows
        if r[0] not in virtual and not any(r[0].startswith(f"{v}_") for v in virtual)
    ]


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


def _filenames(tables: list[str]) -> dict[str, str]:
    """table -> unique, filename-safe stem (unique ignoring case)."""
    taken: set[str] = set()
    out = {}
    for table in tables:
        base = _UNSAFE_FILENAME.sub("_", table).lstrip(".") or "table"
        stem, n = base, 0
        while stem.casefold() in taken:
            n += 1
            stem = f"{base}-{n}"
        taken.add(stem.casefold())
        out[table] = stem
    return out


def export_csv(conn: sqlite3.Connection, exports_root: Path) -> Path:
    """Write <exports_root>/<UTC timestamp>/<table>.csv for every table. Returns the folder."""
    folder = _new_folder(Path(exports_root))
    try:
        conn.execute("BEGIN")  # deferred: the snapshot is taken at the first read below
        try:
            tables = _tables(conn)
            for table, stem in _filenames(tables).items():
                cur = conn.execute(f"SELECT * FROM {_quote_ident(table)}")
                header = [d[0] for d in cur.description]
                with (folder / f"{stem}.csv").open("w", encoding="utf-8-sig", newline="") as f:
                    writer = csv.writer(f)
                    writer.writerow([guard_cell(h) for h in header])
                    for row in cur:
                        writer.writerow([guard_cell(v) for v in row])
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return folder
