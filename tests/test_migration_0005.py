"""0005 rebuilds search_results for databases that already ran the original 0004."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from adsaudit.db.connection import _migration_files, database


def _db_at_0004(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        for version, sql in _migration_files():
            if version > "0004_search":
                break
            conn.executescript(sql)
            conn.execute("INSERT INTO schema_migrations VALUES (?, 'x')", (version,))
        conn.execute("INSERT INTO runs VALUES ('r1', 'acme-demo', 'maintenance', 'succeeded', 'x', 'x', '0', '{}')")
        conn.execute("INSERT INTO searches VALUES ('s1', 'r1', 'credit limits', '{}', 'x', 2, 1, 0)")
        conn.execute("INSERT INTO search_results VALUES ('s1', 'linkedin:1#v0', 0.9, 'central', 1)")
        conn.commit()


def test_old_search_results_survive_and_gain_matched(tmp_path):
    path = tmp_path / "audit.db"
    _db_at_0004(path)
    with database(path) as conn:
        assert "0005_search_all_candidates" in {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        row = conn.execute("SELECT * FROM search_results").fetchone()
        assert dict(row) == {
            "search_id": "s1", "unit_id": "linkedin:1#v0", "relevance": 0.9, "role": "central", "rank": 1, "matched": 1,
        }
        conn.execute("INSERT INTO search_results VALUES ('s1', 'linkedin:2#v0', 0.1, 'none', 2, 0)")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO search_results VALUES ('s1', 'linkedin:3#v0', 0.1, 'bogus', 3, 0)")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
