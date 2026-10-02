"""SQLite access: one database file per workspace, WAL mode, numbered SQL migrations.

Storage: a workspace database must live on a local disk. WAL mode relies on shared memory
and file locking that network filesystems and cloud-synced folders (Dropbox, iCloud Drive,
OneDrive, SMB/NFS shares) do not provide reliably; `connect` warns when WAL can't be enabled.

Transaction policy:
- Connections run in autocommit mode (`autocommit=True`), so the sqlite3 module never opens
  or commits a transaction on its own.
- A single write outside a transaction is committed immediately.
- To make several writes all-or-nothing, wrap them in `with transaction(conn):`, which runs
  `BEGIN IMMEDIATE` ... `COMMIT` and rolls back if the block raises. Transactions do not nest.
- Helper functions (`record_failure`, `record_cost`, `start_run`, ...) never commit; inside a
  caller's `transaction` block their writes stand or fall with the rest of the block.

Migrations: files named `NNNN_snake_case.sql`, applied in numeric order. Each one runs with
its `schema_migrations` row in a single `BEGIN IMMEDIATE` transaction, so a failing migration
leaves no trace and concurrent first opens apply each migration exactly once.
"""

from __future__ import annotations

import re
import sqlite3
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

MIGRATIONS_PACKAGE = "adsaudit.db.migrations"
BUSY_TIMEOUT_MS = 5000
_MIGRATION_NAME = re.compile(r"^\d{4}_[a-z0-9_]+$")


class MigrationError(Exception):
    """A migration could not be applied (or migration files are misnamed)."""

    def __init__(self, version: str, error: BaseException | str):
        self.version = version
        self.error = error
        super().__init__(f"migration {version} failed: {error}")


def connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, autocommit=True)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        warnings.warn(
            f"SQLite could not enable WAL mode for {db_path} (journal_mode={mode}). "
            "Workspaces must be on a local disk, not a network share or cloud-synced folder.",
            UserWarning,
            stacklevel=2,
        )
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Group writes: BEGIN IMMEDIATE ... COMMIT, ROLLBACK if the block raises. Does not nest."""
    if conn.in_transaction:
        raise RuntimeError("transaction() does not nest: a transaction is already open")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _migration_files(directory: Traversable | Path | None = None) -> list[tuple[str, str]]:
    """(version, sql) pairs sorted by numeric prefix. Misnamed or duplicate-numbered files raise."""
    root = directory if directory is not None else resources.files(MIGRATIONS_PACKAGE)
    found: dict[int, str] = {}
    out = []
    for f in root.iterdir():
        if not f.name.endswith(".sql"):
            continue
        version = f.name.removesuffix(".sql")
        if not _MIGRATION_NAME.match(version):
            raise MigrationError(version, f"bad migration file name {f.name!r}; expected NNNN_snake_case.sql")
        number = int(version[:4])
        if number in found:
            raise MigrationError(version, f"duplicate migration number {version[:4]} (also {found[number]})")
        found[number] = version
        out.append((number, version, f.read_text()))
    return [(version, sql) for _, version, sql in sorted(out)]


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply any migrations not yet recorded. Returns the versions applied by this call."""
    if conn.in_transaction:
        raise RuntimeError("migrate() must not run inside an open transaction")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    newly_applied = []
    for version, sql in _migration_files():
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Re-check under the write lock: another process may have applied it meanwhile.
            done = conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone()
            if done:
                conn.execute("COMMIT")
                continue
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, datetime.now(UTC).isoformat(timespec="seconds")),
            )
            conn.execute("COMMIT")
        except BaseException as e:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            if isinstance(e, sqlite3.Error):
                raise MigrationError(version, e) from e
            raise
        newly_applied.append(version)
    return newly_applied


def current_version(conn: sqlite3.Connection) -> str | None:
    row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
    return row["v"]


def open_db(db_path: Path | str) -> sqlite3.Connection:
    """Open and migrate. The caller closes the connection; prefer `database()` where possible."""
    conn = connect(db_path)
    try:
        migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def database(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    """Yield an opened, migrated connection and always close it."""
    conn = open_db(db_path)
    try:
        yield conn
    finally:
        conn.close()
