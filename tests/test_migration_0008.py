"""0008 adds the pages stage's columns and one row per (clean_url, run) to existing databases."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from adsaudit.db.connection import _migration_files, database


def _db_at_0007(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE schema_migrations (version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
        for version, sql in _migration_files():
            if version >= "0008":
                break
            conn.executescript(sql)
            conn.execute("INSERT INTO schema_migrations VALUES (?, 'x')", (version,))
        conn.execute("INSERT INTO runs VALUES ('r1', 'acme-demo', 'competitor', 'succeeded', 'x', 'x', '0', '{}')")
        conn.execute("INSERT INTO pages (page_id, run_id, clean_url, status) VALUES "
                     "('p1', 'r1', 'https://www.acme-data.example/', 'ok')")
        conn.commit()


def test_old_pages_rows_survive_and_gain_the_new_columns(tmp_path):
    path = tmp_path / "audit.db"
    _db_at_0007(path)
    with database(path) as conn:
        assert "0008_pages_fetch" in {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        row = dict(conn.execute("SELECT * FROM pages").fetchone())
        assert row["page_id"] == "p1" and row["status"] == "ok"
        for column in ("fetcher", "http_status", "redirect_chain", "error", "lines", "content_changed"):
            assert column in row and row[column] is None
        with pytest.raises(sqlite3.IntegrityError):  # one row per URL per run
            conn.execute("INSERT INTO pages (page_id, run_id, clean_url) VALUES ('p2', 'r1', 'https://www.acme-data.example/')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE pages SET content_changed = 2 WHERE page_id = 'p1'")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
