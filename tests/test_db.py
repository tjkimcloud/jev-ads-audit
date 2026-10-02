import sqlite3
import threading
import warnings

import pytest

from adsaudit.db import connection
from adsaudit.db.connection import (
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


def test_open_db_creates_tables(tmp_path):
    conn = open_db(tmp_path / "audit.db")
    assert {"runs", "failures", "costs", "schema_migrations"} <= _tables(conn)
    assert current_version(conn) == "0001_init"


def test_migrations_are_applied_once(tmp_path):
    conn = open_db(tmp_path / "audit.db")
    assert migrate(conn) == []
    count = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
    assert count == 1


def test_wal_and_foreign_keys_enabled(tmp_path):
    conn = open_db(tmp_path / "audit.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_reopening_existing_db_keeps_data(tmp_path):
    db = tmp_path / "audit.db"
    conn = open_db(db)
    conn.execute(
        "INSERT INTO runs VALUES ('r1','w','competitor','running','2026-10-02T00:00:00+00:00',NULL,'0.1.0','{}')"
    )
    conn.commit()
    conn.close()
    assert open_db(db).execute("SELECT run_id FROM runs").fetchone()["run_id"] == "r1"


GOOD_0001 = connection._migration_files()[0]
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

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    assert "half_done" not in _tables(conn)
    assert _ledger(conn) == ["0001_init"]
    conn.close()

    with pytest.raises(MigrationError) as second:
        open_db(db)
    assert second.value.version == "0002_bad"
    assert "already exists" not in str(second.value)


def test_transaction_rolls_back_helper_writes(tmp_path):
    from adsaudit.ops.failures import count_by_outcome, record_failure
    from adsaudit.ops.manifest import start_run

    conn = open_db(tmp_path / "audit.db")
    run_id = start_run(conn, "w", "competitor", {})
    with pytest.raises(RuntimeError):
        with transaction(conn):
            record_failure(conn, run_id, "media", "HTTP 403", "skipped")
            raise RuntimeError("boom")
    assert count_by_outcome(conn) == {}


def test_write_outside_transaction_persists_without_commit(tmp_path):
    from adsaudit.ops.failures import record_failure
    from adsaudit.ops.manifest import start_run

    db = tmp_path / "audit.db"
    conn = open_db(db)
    run_id = start_run(conn, "w", "competitor", {})
    record_failure(conn, run_id, "media", "HTTP 403", "skipped")
    other = connect(db)
    assert other.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 1


def test_transaction_commits_on_success_and_rejects_nesting(tmp_path):
    db = tmp_path / "audit.db"
    conn = open_db(db)
    with transaction(conn):
        conn.execute(
            "INSERT INTO runs VALUES ('r1','w','competitor','running','2026-10-02T00:00:00+00:00',NULL,'0.1.0','{}')"
        )
        with pytest.raises(RuntimeError):
            with transaction(conn):
                pass
    assert connect(db).execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1


def test_two_connections_migrate_same_new_file(tmp_path):
    db = tmp_path / "audit.db"
    a, b = connect(db), connect(db)
    assert migrate(a) == ["0001_init"]
    assert migrate(b) == []
    assert _ledger(a) == ["0001_init"]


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
    assert _ledger(connect(db)) == ["0001_init"]


def test_busy_timeout_set(tmp_path):
    assert connect(tmp_path / "audit.db").execute("PRAGMA busy_timeout").fetchone()[0] == 5000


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
        connect(":memory:")


def test_wal_on_local_disk_does_not_warn(tmp_path):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        connect(tmp_path / "audit.db")


def test_database_context_manager_closes(tmp_path):
    with database(tmp_path / "audit.db") as conn:
        assert current_version(conn) == "0001_init"
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")


def test_database_closes_on_error(tmp_path):
    with pytest.raises(RuntimeError):
        with database(tmp_path / "audit.db") as conn:
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
