import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
import warnings
from contextlib import closing
from pathlib import Path

import pytest

from adsaudit.errors import UserError
from adsaudit.db import connection
from adsaudit.db.connection import (
    DatabaseError,
    ForeignDatabaseError,
    MigrationError,
    connect,
    current_version,
    database,
    migrate,
    open_db,
    transaction,
)


def _tables(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return {r["name"] for r in rows}


def _scalar(db, sql):
    """One value from a fresh, always-closed connection (sees only committed data)."""
    with closing(sqlite3.connect(db)) as c:
        return c.execute(sql).fetchone()[0]


def _ledger_of(db):
    with closing(sqlite3.connect(db)) as c:
        c.row_factory = sqlite3.Row
        return _ledger(c)


@pytest.fixture
def db(tmp_path):
    return tmp_path / "audit.db"


@pytest.fixture
def conn(db):
    with database(db) as c:
        yield c


def test_open_db_creates_tables(conn):
    assert {"runs", "failures", "costs", "schema_migrations"} <= _tables(conn)
    assert current_version(conn) == LATEST


def test_migrations_are_applied_once(conn):
    assert migrate(conn) == []
    count = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    assert count == len(ALL_VERSIONS)


def test_wal_and_foreign_keys_enabled(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_reopening_existing_db_keeps_data(tmp_path):
    db = tmp_path / "audit.db"
    conn = open_db(db)
    conn.execute(
        "INSERT INTO runs VALUES ('r1','w','competitor','running','2026-10-02T00:00:00+00:00',NULL,'0.1.0','{}')"
    )
    conn.close()
    with database(db) as again:
        assert again.execute("SELECT run_id FROM runs").fetchone()["run_id"] == "r1"


GOOD_0001 = connection._migration_files()[0]
ALL_VERSIONS = [v for v, _ in connection._migration_files()]
LATEST = ALL_VERSIONS[-1]
BAD_0002 = ("0002_bad", "CREATE TABLE half_done (x INTEGER);\nCREATE TABLE oops (;\n")


def _ledger(conn):
    return [r["version"] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]


def test_failed_migration_is_rolled_back_and_fails_the_same_way_again(tmp_path, monkeypatch):
    monkeypatch.setattr(connection, "_migration_files", lambda: [GOOD_0001, BAD_0002])
    db = tmp_path / "audit.db"
    with pytest.raises(MigrationError) as first:
        open_db(db)
    assert first.value.version == "0002_bad"
    assert isinstance(first.value.__cause__, sqlite3.Error)

    with closing(sqlite3.connect(db)) as raw:
        raw.row_factory = sqlite3.Row
        assert "half_done" not in _tables(raw)
        assert _ledger(raw) == ["0001_init"]

    with pytest.raises(MigrationError) as second:
        open_db(db)
    assert second.value.version == "0002_bad"
    assert "already exists" not in str(second.value)


def test_transaction_rolls_back_helper_writes(conn):
    from adsaudit.ops.failures import count_by_outcome, record_failure
    from adsaudit.ops.manifest import start_run

    run_id = start_run(conn, "w", "competitor", {})
    with pytest.raises(RuntimeError):
        with transaction(conn):
            record_failure(conn, run_id, "media", "HTTP 403", "skipped")
            raise RuntimeError("boom")
    assert count_by_outcome(conn) == {}


def test_write_outside_transaction_persists_without_commit(db, conn):
    from adsaudit.ops.failures import record_failure
    from adsaudit.ops.manifest import start_run

    run_id = start_run(conn, "w", "competitor", {})
    record_failure(conn, run_id, "media", "HTTP 403", "skipped")
    assert _scalar(db, "SELECT COUNT(*) FROM failures") == 1


def test_transaction_commits_on_success_and_rejects_nesting(db, conn):
    with transaction(conn):
        conn.execute(
            "INSERT INTO runs VALUES ('r1','w','competitor','running','2026-10-02T00:00:00+00:00',NULL,'0.1.0','{}')"
        )
        with pytest.raises(RuntimeError):
            with transaction(conn):
                pass
    assert _scalar(db, "SELECT COUNT(*) FROM runs") == 1


def test_two_connections_migrate_same_new_file(tmp_path):
    db = tmp_path / "audit.db"
    with closing(connect(db)) as a, closing(connect(db)) as b:
        assert migrate(a) == ALL_VERSIONS
        assert migrate(b) == []
        assert _ledger(a) == ALL_VERSIONS


def test_concurrent_first_open_threads(tmp_path):
    db = tmp_path / "audit.db"
    errors, start = [], threading.Barrier(4)

    def worker():
        try:
            start.wait()
            with database(db):
                pass
        except Exception as e:  # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert _ledger_of(db) == ALL_VERSIONS


def test_busy_timeout_set(tmp_path):
    with closing(connect(tmp_path / "audit.db")) as c:
        assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_migration_names_are_validated(tmp_path):
    (tmp_path / "0001_init.sql").write_text("SELECT 1;")
    (tmp_path / "2_Bad-Name.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="2_Bad-Name"):
        connection._migration_files(tmp_path)


def test_migrations_sort_by_integer_prefix(tmp_path):
    for name in ("0010_ten", "0002_two", "0001_one"):
        (tmp_path / f"{name}.sql").write_text("SELECT 1;")
    assert [v for v, _ in connection._migration_files(tmp_path)] == ["0001_one", "0002_two", "0010_ten"]


def test_duplicate_migration_number_is_rejected(tmp_path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1;")
    (tmp_path / "0001_b.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="0001"):
        connection._migration_files(tmp_path)


def test_non_wal_journal_mode_warns():
    # An in-memory database cannot use WAL, standing in for a filesystem that refuses it.
    with pytest.warns(UserWarning, match="local disk"):
        connect(":memory:").close()


def test_wal_on_local_disk_does_not_warn(tmp_path):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        connect(tmp_path / "audit.db").close()


def test_database_context_manager_closes(tmp_path):
    with database(tmp_path / "audit.db") as conn:
        assert current_version(conn) == LATEST
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_database_closes_on_error(tmp_path):
    with pytest.raises(RuntimeError):
        with database(tmp_path / "audit.db") as conn:
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


# --- round 2: race-free first open, safe transaction failure paths -----------------------------

REPO_ROOT = Path(__file__).resolve().parent.parent

_CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from adsaudit.db.connection import database
    db, ready, go = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    ready.touch()
    deadline = time.monotonic() + 20
    while not go.exists():
        if time.monotonic() > deadline:
            sys.exit("never got the go signal")
        time.sleep(0.001)
    with database(db) as conn:
        n = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        assert n == int(sys.argv[4]), n
    """
)


def test_concurrent_first_open_processes(tmp_path):
    procs_per_round, rounds = 6, 4
    for rnd in range(rounds):
        db = tmp_path / f"round{rnd}.db"
        go = tmp_path / f"go{rnd}"
        readies = [tmp_path / f"ready{rnd}-{i}" for i in range(procs_per_round)]
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(db), str(r), str(go), str(len(ALL_VERSIONS))],
                cwd=REPO_ROOT,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            for r in readies
        ]
        deadline = time.monotonic() + 30
        while not all(r.exists() for r in readies):
            assert time.monotonic() < deadline, "children never became ready"
            time.sleep(0.005)
        go.touch()
        results = []
        for p in procs:
            _, err = p.communicate(timeout=30)  # also closes the pipes
            results.append((p.returncode, err))
        assert [code for code, _ in results] == [0] * procs_per_round, [err for _, err in results if err]
        assert _ledger_of(db) == ALL_VERSIONS


def test_connect_retries_busy_wal_switch(tmp_path, monkeypatch):
    # PRAGMA journal_mode=WAL returns SQLITE_BUSY at once (it ignores busy_timeout); connect must retry.
    db = tmp_path / "audit.db"
    sqlite3.connect(db).close()
    holder = sqlite3.connect(db, autocommit=True, check_same_thread=False)
    holder.execute("BEGIN EXCLUSIVE")
    timer = threading.Timer(0.2, lambda: holder.execute("COMMIT"))
    timer.start()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            with closing(connect(db)) as conn:
                assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        timer.join()
        holder.close()


def test_connect_missing_folder_is_user_error(tmp_path):
    with pytest.raises(DatabaseError, match="no-such-dir"):
        connect(tmp_path / "no-such-dir" / "audit.db")
    assert issubclass(DatabaseError, UserError)


def test_connect_not_a_database_is_user_error(tmp_path):
    db = tmp_path / "audit.db"
    db.write_bytes(b"this is not sqlite " * 200)
    with pytest.raises(DatabaseError, match="audit.db"):
        connect(db)


def _seed_run(conn, run_id="r1"):
    conn.execute(
        "INSERT INTO runs VALUES (?,'w','competitor','running','2026-10-02T00:00:00+00:00',NULL,'0.1.0','{}')",
        (run_id,),
    )


def test_deferred_fk_violation_at_commit_leaves_connection_usable(db, conn):
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        with transaction(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")
            conn.execute(
                "INSERT INTO failures (run_id, stage, error, outcome, at) "
                "VALUES ('missing', 's', 'e', 'skipped', '2026-10-02')"
            )
    assert not conn.in_transaction
    with transaction(conn):
        _seed_run(conn, "r1")
    _seed_run(conn, "r2")
    assert _scalar(db, "SELECT COUNT(*) FROM runs") == 2
    assert _scalar(db, "SELECT COUNT(*) FROM failures") == 0


def test_disk_full_surfaces_original_error(conn):
    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    conn.execute(f"PRAGMA max_page_count = {pages}")
    with pytest.raises(sqlite3.OperationalError, match="full"):
        with transaction(conn):
            for i in range(50):
                _seed_run(conn, f"r{i}-" + "x" * 4000)
    assert not conn.in_transaction


def test_block_that_ends_the_transaction_is_an_error(conn):
    with pytest.raises(RuntimeError, match="transaction ended inside the block"):
        with transaction(conn):
            conn.execute("COMMIT")
    assert not conn.in_transaction


def test_ledger_creation_failure_is_migration_error(tmp_path):
    with closing(connect(tmp_path / "audit.db")) as conn:
        conn.execute("PRAGMA query_only = ON")
        with pytest.raises(MigrationError):
            migrate(conn)
        assert not conn.in_transaction


@pytest.mark.parametrize(
    "sql",
    [
        "BEGIN;\nCREATE TABLE a (x);\nCOMMIT;",
        "CREATE TABLE a (x);\n-- note\n  commit ;",
        "SAVEPOINT sp; CREATE TABLE a (x); RELEASE sp;",
        "CREATE TABLE a (x); /* c */ END TRANSACTION;",
        "CREATE TABLE a (x); ROLLBACK;",
    ],
)
def test_migration_with_transaction_control_is_rejected(tmp_path, sql):
    (tmp_path / "0001_x.sql").write_text(sql)
    with pytest.raises(MigrationError, match="0001_x"):
        connection._migration_files(tmp_path)


def test_trigger_bodies_and_strings_are_not_transaction_control(tmp_path):
    (tmp_path / "0001_x.sql").write_text(
        "CREATE TABLE a (x TEXT DEFAULT 'BEGIN; COMMIT;');\n"
        "CREATE TRIGGER t AFTER INSERT ON a BEGIN\n  UPDATE a SET x = 'end';\nEND;\n"
    )
    assert [v for v, _ in connection._migration_files(tmp_path)] == ["0001_x"]


def test_script_that_ends_transaction_is_migration_error(tmp_path, monkeypatch):
    sneaky = ("0002_sneaky", "CREATE TABLE sneaky (x);\nCOMMIT;\n")
    monkeypatch.setattr(connection, "_migration_files", lambda: [GOOD_0001, sneaky])
    db = tmp_path / "audit.db"
    with pytest.raises(MigrationError) as err:
        open_db(db)
    assert err.value.version == "0002_sneaky"
    assert _ledger_of(db) == ["0001_init"]


# --- round 3: lock only for pending migrations, foreign databases ------------------------------


@pytest.fixture
def short_busy(monkeypatch):
    monkeypatch.setattr(connection, "BUSY_TIMEOUT_MS", 100)


@pytest.fixture
def other_writer(db):
    """Another connection holding the write lock on an up-to-date database."""
    with database(db):
        pass
    holder = sqlite3.connect(db, autocommit=True)
    holder.execute("BEGIN IMMEDIATE")
    yield holder
    holder.execute("ROLLBACK")
    holder.close()


def test_up_to_date_db_opens_while_another_process_writes(db, short_busy, other_writer):
    with database(db) as conn:
        assert current_version(conn) == LATEST


def test_pending_migration_under_held_lock_is_database_error(db, short_busy, other_writer, monkeypatch):
    real = connection._migration_files()
    more = ("9999_more", "CREATE TABLE more_stuff (x INTEGER);")
    monkeypatch.setattr(connection, "_migration_files", lambda: [*real, more])
    with pytest.raises(DatabaseError, match="audit.db") as err:
        open_db(db)
    assert not isinstance(err.value, MigrationError)
    assert "9999_more" in str(err.value)


def test_commit_then_begin_inside_block_is_detected(conn):
    with pytest.raises(RuntimeError, match="transaction ended inside the block"):
        with transaction(conn):
            _seed_run(conn, "r1")
            conn.execute("COMMIT")
            conn.execute("BEGIN")
            _seed_run(conn, "r2")
    assert not conn.in_transaction
    assert [r["run_id"] for r in conn.execute("SELECT run_id FROM runs")] == ["r1"]


def _make_foreign(db, *statements):
    with closing(sqlite3.connect(db)) as other_app:
        for stmt in statements:
            other_app.execute(stmt)
        other_app.commit()


def _assert_untouched(db, before):
    """Main file byte-identical, and no write-ahead content added beside it.

    A read-only probe of a WAL-mode file (only adsaudit's own here) may leave an empty -wal
    and a -shm, as any SQLite reader does; a rollback-journal file gets no sidecars at all.
    """
    assert db.read_bytes() == before
    wal = db.with_name(db.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    assert not db.with_name(db.name + "-journal").exists()


def _assert_no_sidecars(db):
    assert sorted(p.name for p in db.parent.iterdir() if p.name.startswith(db.name)) == [db.name]


def test_foreign_sqlite_file_is_refused_untouched(db):
    _make_foreign(db, "CREATE TABLE runs (id INTEGER PRIMARY KEY, name TEXT)", "INSERT INTO runs VALUES (1, 'x')")
    before = db.read_bytes()
    with pytest.raises(ForeignDatabaseError, match=r"audit\.db is not an adsaudit database \(found 1 objects"):
        open_db(db)
    _assert_untouched(db, before)
    _assert_no_sidecars(db)
    assert issubclass(ForeignDatabaseError, DatabaseError) and issubclass(ForeignDatabaseError, UserError)


def test_rails_style_ledger_is_refused_untouched(db):
    # Same ledger table name, different columns and version format.
    _make_foreign(
        db,
        "CREATE TABLE schema_migrations (version TEXT PRIMARY KEY)",
        "INSERT INTO schema_migrations VALUES ('20240101000000')",
        "CREATE TABLE users (id INTEGER PRIMARY KEY)",
    )
    before = db.read_bytes()
    with pytest.raises(ForeignDatabaseError, match="not an adsaudit database"):
        open_db(db)
    _assert_untouched(db, before)
    _assert_no_sidecars(db)


def test_view_only_file_is_refused_untouched(db):
    _make_foreign(db, "CREATE VIEW v AS SELECT 1 AS one")
    before = db.read_bytes()
    with pytest.raises(ForeignDatabaseError, match=r"found 1 objects"):
        open_db(db)
    _assert_untouched(db, before)
    _assert_no_sidecars(db)


def test_database_from_newer_adsaudit_is_refused_untouched(db):
    with database(db) as conn:
        conn.execute("INSERT INTO schema_migrations VALUES ('0099_future', '2027-01-01T00:00:00+00:00')")
    before = db.read_bytes()
    with pytest.raises(DatabaseError, match="0099_future.*upgrade") as err:
        open_db(db)
    assert not isinstance(err.value, ForeignDatabaseError)
    _assert_untouched(db, before)


def test_not_a_database_file_is_untouched(db):
    db.write_bytes(b"this is not sqlite " * 200)
    with pytest.raises(DatabaseError):
        open_db(db)
    assert db.read_bytes() == b"this is not sqlite " * 200


def test_empty_existing_sqlite_file_is_adopted(db):
    _make_foreign(db)  # valid SQLite file, no schema objects
    with database(db) as conn:
        assert current_version(conn) == LATEST


def test_ledger_creation_under_held_lock_is_database_error(db, short_busy):
    with closing(sqlite3.connect(db)) as setup:  # empty WAL-mode file, no tables yet
        assert setup.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    holder = sqlite3.connect(db, autocommit=True)
    holder.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(DatabaseError, match="audit.db.*locked"):
            open_db(db)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
