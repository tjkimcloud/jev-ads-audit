from adsaudit.db.connection import current_version, migrate, open_db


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
