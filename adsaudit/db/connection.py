"""SQLite access: one database file per workspace, WAL mode, numbered SQL migrations.

Storage: a workspace database must live on a local disk. WAL mode relies on shared memory
and file locking that network filesystems and cloud-synced folders (Dropbox, iCloud Drive,
OneDrive, SMB/NFS shares) do not provide reliably; `connect` warns when WAL can't be enabled.

Ownership: `connect` never writes to a file it doesn't own. An existing non-empty file is first
inspected read-only; it is adopted only if it has no schema objects or carries the adsaudit
ledger with versions this code knows. Another application's database raises
ForeignDatabaseError, a database from a newer adsaudit raises DatabaseError, and either way
the file is left as it was.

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
leaves no trace and concurrent first opens apply each migration exactly once. Because the
runner owns the transaction, migration files must not contain transaction-control statements
(BEGIN, COMMIT, END, ROLLBACK, SAVEPOINT, RELEASE); such files are rejected.

Foreign keys stay ON while migrations run, and `PRAGMA foreign_keys` is a no-op inside a
transaction, so a migration cannot switch it off. The SQLite "12-step" table rebuild (create
new table, copy, drop old, rename) needs foreign keys off; the first migration that needs one
will have to add an opt-out to the runner (e.g. a per-file marker that runs it with foreign
keys disabled and a `PRAGMA foreign_key_check` before COMMIT).
"""

from __future__ import annotations

import re
import sqlite3
import time
import warnings
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path

from adsaudit.errors import UserError

MIGRATIONS_PACKAGE = "adsaudit.db.migrations"
BUSY_TIMEOUT_MS = 5000
_MIGRATION_NAME = re.compile(r"^\d{4}_[a-z0-9_]+$")
_BUSY_RETRY_SLEEP_S = 0.025
_BUSY_CODES = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
_TXN_CONTROL = {"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE"}
_LEADING_NOISE = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)*", re.S)
_FIRST_WORD = re.compile(r"[A-Za-z]+")


class DatabaseError(UserError):
    """The workspace database file can't be opened (missing folder, not a database, locked)."""


class ForeignDatabaseError(DatabaseError):
    """The file is a SQLite database, but another application's. It is left untouched."""


class MigrationError(Exception):
    """A migration could not be applied (or migration files are misnamed)."""

    def __init__(self, version: str, error: BaseException | str):
        self.version = version
        self.error = error
        super().__init__(f"migration {version} failed: {error}")


def _is_busy(e: sqlite3.Error) -> bool:
    return (getattr(e, "sqlite_errorcode", 0) & 0xFF) in _BUSY_CODES


def _enable_wal(conn: sqlite3.Connection) -> str:
    """Switch to WAL if needed. Returns the resulting journal mode.

    Changing journal_mode returns SQLITE_BUSY immediately (the busy handler is not consulted),
    so concurrent first opens retry here for up to BUSY_TIMEOUT_MS.
    """
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if mode != "wal":
                mode = str(conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
            return mode
        except sqlite3.OperationalError as e:
            if not _is_busy(e) or time.monotonic() >= deadline:
                raise
            time.sleep(_BUSY_RETRY_SLEEP_S)


_SCHEMA_OBJECTS = (
    "SELECT type, name FROM sqlite_master "
    "WHERE type IN ('table', 'view', 'index', 'trigger') AND name NOT LIKE 'sqlite_%'"
)


def _check_ownership(conn: sqlite3.Connection, db_path: Path | str, known: set[str]) -> bool:
    """Raise unless the database is ours or empty. Returns True if it has our ledger.

    Ours = no schema objects at all, or our ledger (version + applied_at columns) recording
    only versions this code knows. Reads only; never writes.
    """
    objects = conn.execute(_SCHEMA_OBJECTS).fetchall()
    if not objects:
        return False
    names = {(r[0], r[1]) for r in objects}
    columns = set()
    if ("table", "schema_migrations") in names:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(schema_migrations)")}
    versions = (
        [r[0] for r in conn.execute("SELECT version FROM schema_migrations")]
        if columns == {"version", "applied_at"}
        else None
    )
    if versions is None or any(not _MIGRATION_NAME.match(str(v)) for v in versions):
        raise ForeignDatabaseError(
            f"{db_path} is not an adsaudit database (found {len(objects)} objects, no adsaudit ledger). "
            "It was left untouched; point the workspace at a new or adsaudit-created file."
        )
    if unknown := sorted(set(versions) - known):
        raise DatabaseError(
            f"{db_path} records migrations this adsaudit version doesn't have ({', '.join(unknown[:5])}). "
            "It was created by a newer adsaudit: upgrade adsaudit to open it. The file was left untouched."
        )
    return True


def _probe_existing(db_path: Path | str) -> None:
    """Before any write, check an existing non-empty file read-only and refuse foreign ones."""
    if str(db_path) == ":memory:":
        return
    path = Path(db_path)
    if not path.is_file() or path.stat().st_size == 0:
        return
    known = {version for version, _ in _migration_files()}
    uri = f"{path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, autocommit=True, timeout=BUSY_TIMEOUT_MS / 1000)) as ro:
        _check_ownership(ro, db_path, known)


def connect(db_path: Path | str) -> sqlite3.Connection:
    conn = None
    try:
        _probe_existing(db_path)
        conn = sqlite3.connect(db_path, autocommit=True)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        mode = _enable_wal(conn)
        conn.execute("PRAGMA foreign_keys=ON")
    except sqlite3.Error as e:
        if conn is not None:
            conn.close()
        raise DatabaseError(
            f"Can't open workspace database {db_path}: {e}. "
            "Check that the folder exists and the file is an adsaudit database that no other "
            "process is holding locked."
        ) from e
    if mode != "wal":
        warnings.warn(
            f"SQLite could not enable WAL mode for {db_path} (journal_mode={mode}). "
            "Workspaces must be on a local disk, not a network share or cloud-synced folder.",
            UserWarning,
            stacklevel=2,
        )
    return conn


def _rollback_quietly(conn: sqlite3.Connection, original: BaseException) -> None:
    """Roll back if a transaction is still open, never masking the original error."""
    if not conn.in_transaction:
        return  # SQLite already rolled back (e.g. SQLITE_FULL) or the block ended it
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error as rb:
        original.add_note(f"rollback also failed: {rb}")


_TXN_MARKER = "adsaudit_txn"


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Group writes: BEGIN IMMEDIATE ... COMMIT, ROLLBACK if anything fails. Does not nest.

    The block must not commit or roll back itself; that raises RuntimeError. A marker savepoint
    taken right after BEGIN catches a block that commits and then begins a new transaction.
    """
    if conn.in_transaction:
        raise RuntimeError("transaction() does not nest: a transaction is already open")
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(f"SAVEPOINT {_TXN_MARKER}")
        yield conn
        if not conn.in_transaction:
            raise RuntimeError("transaction ended inside the block")
        try:
            conn.execute(f"RELEASE {_TXN_MARKER}")
        except sqlite3.OperationalError as e:
            if "no such savepoint" in str(e):
                raise RuntimeError("transaction ended inside the block") from e
            raise
        conn.execute("COMMIT")
    except BaseException as e:
        _rollback_quietly(conn, e)
        raise


def _statements(sql: str) -> Iterator[str]:
    """Split a script into complete statements (trigger bodies and quoted ';' stay intact)."""
    buf = ""
    for piece in sql.split(";"):
        buf += piece + ";"
        if sqlite3.complete_statement(buf):
            yield buf
            buf = ""
    if buf.strip(" \t\r\n;"):
        yield buf


def _transaction_control(sql: str) -> str | None:
    """The first transaction-control keyword used as a statement, if any."""
    for stmt in _statements(sql):
        body = _LEADING_NOISE.sub("", stmt)
        word = _FIRST_WORD.match(body)
        if word and word.group(0).upper() in _TXN_CONTROL:
            return word.group(0).upper()
    return None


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
        sql = f.read_text()
        if keyword := _transaction_control(sql):
            raise MigrationError(
                version, f"{f.name} contains a {keyword} statement; the migration runner owns the transaction"
            )
        out.append((number, version, sql))
    return [(version, sql) for _, version, sql in sorted(out)]


def _db_file(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    return row[2] or ":memory:"


def _locked(conn: sqlite3.Connection, what: str) -> DatabaseError:
    return DatabaseError(
        f"Can't {what}: workspace database {_db_file(conn)} is locked by another adsaudit process "
        f"(waited {BUSY_TIMEOUT_MS} ms). Let the other run finish, then retry."
    )


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Apply any migrations not yet recorded. Returns the versions applied by this call.

    The ledger is read without a lock, so opening an up-to-date database never waits on
    other writers. Only pending migrations take the write lock (and re-check the ledger).
    """
    if conn.in_transaction:
        raise RuntimeError("migrate() must not run inside an open transaction")
    files = _migration_files()
    known = {version for version, _ in files}
    try:
        # connect() already refused foreign files before writing; re-check for callers that
        # built their own connection.
        has_ledger = _check_ownership(conn, _db_file(conn), known)
        if not has_ledger:
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
            except sqlite3.OperationalError as e:
                if _is_busy(e):
                    raise _locked(conn, "create the migration ledger") from e
                raise
        applied = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    except sqlite3.Error as e:
        raise MigrationError("schema_migrations", e) from e

    newly_applied = []
    for version, sql in files:
        if version in applied:
            continue
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            if _is_busy(e):
                raise _locked(conn, f"apply migration {version}") from e
            raise MigrationError(version, e) from e
        try:
            # Re-check under the write lock: another process may have applied it meanwhile.
            done = conn.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone()
            if done:
                conn.execute("COMMIT")
                continue
            conn.executescript(sql)
            if not conn.in_transaction:
                raise MigrationError(version, "the script ended the migration transaction")
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, datetime.now(UTC).isoformat(timespec="seconds")),
            )
            conn.execute("COMMIT")
        except BaseException as e:
            _rollback_quietly(conn, e)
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
