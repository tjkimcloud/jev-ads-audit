"""Migration 0002: ad, variant, asset, page, element, judgment and review tables."""

import sqlite3
from contextlib import closing

import pytest

from adsaudit.db import connection
from adsaudit.db.connection import database, migrate

NEW_TABLES = {
    "advertisers", "ads", "variants", "assets", "pages", "ad_pages", "elements", "judgments", "reviews",
}


def _tables(conn):
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _fk_columns(conn, table):
    return [tuple(r["from"] for r in group) for group in _fk_groups(conn, table)]


def _fk_groups(conn, table):
    groups: dict[int, list] = {}
    for r in conn.execute(f"PRAGMA foreign_key_list({table})"):
        groups.setdefault(r["id"], []).append(r)
    return [sorted(g, key=lambda r: r["seq"]) for g in groups.values()]


def _indexed_prefixes(conn, table):
    prefixes = set()
    for idx in conn.execute(f"PRAGMA index_list({table})"):
        cols = tuple(r["name"] for r in conn.execute(f"PRAGMA index_info({idx['name']})"))
        for n in range(1, len(cols) + 1):
            prefixes.add(cols[:n])
    return prefixes


@pytest.fixture
def conn(tmp_path):
    with database(tmp_path / "audit.db") as c:
        yield c


def _run(conn, run_id="r1"):
    conn.execute(
        "INSERT INTO runs VALUES (?, 'w', 'competitor', 'running', '2026-10-03T00:00:00+00:00', NULL, '0.1.0', '{}')",
        (run_id,),
    )


def _ad(conn, record_id="linkedin:1", platform_id="acme-data"):
    conn.execute(
        "INSERT OR IGNORE INTO advertisers (brand, platform, platform_id, kind, verified) "
        "VALUES ('Acme Data', 'linkedin', ?, 'page', 1)",
        (platform_id,),
    )
    conn.execute(
        "INSERT INTO ads (record_id, platform, brand, advertiser_platform_id, format, is_subject_brand) "
        "VALUES (?, 'linkedin', 'Acme Data', ?, 'image', 1)",
        (record_id, platform_id),
    )


def test_fresh_db_has_all_tables(conn):
    assert NEW_TABLES <= _tables(conn)
    assert conn.execute("SELECT 1 FROM schema_migrations WHERE version = '0002_ads'").fetchone()


def test_applies_on_top_of_a_b0_database(tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    only_b0 = [f for f in connection._migration_files() if f[0] == "0001_init"]
    monkeypatch.setattr(connection, "_migration_files", lambda: only_b0)
    with database(db) as c:
        c.execute(
            "INSERT INTO runs VALUES ('old', 'w', 'competitor', 'succeeded', '2026-10-01T00:00:00+00:00', "
            "NULL, '0.1.0', '{}')"
        )
        assert not (NEW_TABLES & _tables(c))
    monkeypatch.undo()
    with database(db) as c:
        assert NEW_TABLES <= _tables(c)
        assert c.execute("SELECT run_id FROM runs").fetchone()[0] == "old"
        assert migrate(c) == []


def test_foreign_keys_are_enforced(conn):
    _run(conn)
    _ad(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO variants (variant_id, record_id, version_index) VALUES ('linkedin:404#v0', 'linkedin:404', 0)"
        )
    with pytest.raises(sqlite3.IntegrityError):  # advertiser must exist
        conn.execute(
            "INSERT INTO ads (record_id, platform, brand, advertiser_platform_id, format, is_subject_brand) "
            "VALUES ('linkedin:2', 'linkedin', 'Acme Data', 'nobody', 'image', 1)"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE ads SET last_observed_run = 'no-such-run'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO reviews (judgment_id, reviewer, decision, at) VALUES (999, 'a', 'confirm', 'now')"
        )


def test_check_constraints(conn):
    _ad(conn)
    conn.execute(
        "INSERT INTO variants (variant_id, record_id, version_index) VALUES ('linkedin:1#v0', 'linkedin:1', 0)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO ads (record_id, platform, brand, advertiser_platform_id, format, is_subject_brand) "
            "VALUES ('linkedin:3', 'linkedin', 'Acme Data', 'acme-data', 'hologram', 1)"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO assets (asset_id, record_id, variant_id, kind, position) "
            "VALUES ('linkedin:1#v0/a0', 'linkedin:1', 'linkedin:1#v0', 'gif', 0)"
        )
    with pytest.raises(sqlite3.IntegrityError):  # same version twice
        conn.execute(
            "INSERT INTO variants (variant_id, record_id, version_index) VALUES ('other', 'linkedin:1', 0)"
        )


def test_judgment_routing_and_uniqueness(conn):
    _run(conn)
    _ad(conn)
    conn.execute(
        "INSERT INTO variants (variant_id, record_id, version_index) VALUES ('linkedin:1#v0', 'linkedin:1', 0)"
    )
    conn.execute(
        "INSERT INTO elements (unit_id, element, record_id, variant_id, payload, extraction_method) "
        "VALUES ('linkedin:1#v0', 'hook', 'linkedin:1', 'linkedin:1#v0', '{}', 'code')"
    )
    insert = (
        "INSERT INTO judgments (unit_id, element, question_id, pack, pack_version, model, answer, routed_to, "
        "run_id, at, state_sha256) VALUES ('linkedin:1#v0', 'hook', 'hook_type', 'core', 'core@1', 'jev-1.13.0', "
        "'\"pain\"', ?, 'r1', 'now', 'sha-a')"
    )
    conn.execute(insert, ("none",))
    # The same question on changed content is a new judgment; the old one stays as history.
    conn.execute(insert.replace("'sha-a'", "'sha-b'"), ("none",))
    with pytest.raises(sqlite3.IntegrityError):  # state hash is required
        conn.execute(insert.replace("'sha-a'", "NULL"), ("none",))
    with pytest.raises(sqlite3.IntegrityError):  # duplicate judgment
        conn.execute(insert, ("human",))
    with pytest.raises(sqlite3.IntegrityError):  # bad routing
        conn.execute(insert.replace("hook_type", "names_pain"), ("robot",))
    with pytest.raises(sqlite3.IntegrityError):  # judgment for an element that doesn't exist
        conn.execute(insert.replace("'hook'", "'body'"), ("none",))
    jid = conn.execute("SELECT judgment_id FROM judgments ORDER BY judgment_id").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO reviews (judgment_id, reviewer, decision, at) VALUES (?, 'a', 'approve', 'now')", (jid,)
        )
    with pytest.raises(sqlite3.IntegrityError):  # reviewer required
        conn.execute("INSERT INTO reviews (judgment_id, decision, at) VALUES (?, 'confirm', 'now')", (jid,))
    conn.execute("INSERT INTO reviews (judgment_id, reviewer, decision, at) VALUES (?, 'a', 'confirm', 'now')", (jid,))


def test_every_foreign_key_is_indexed(conn):
    for table in sorted(NEW_TABLES):
        indexed = _indexed_prefixes(conn, table)
        for cols in _fk_columns(conn, table):
            assert cols in indexed, f"{table}{cols} has no index"


def test_judgment_lookup_indexes(conn):
    indexed = _indexed_prefixes(conn, "judgments")
    assert ("question_id",) in indexed
    assert ("confidence",) in indexed


def test_foreign_key_check_clean_after_migration(tmp_path):
    with database(tmp_path / "audit.db") as c:
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    with closing(sqlite3.connect(tmp_path / "audit.db")) as raw:
        assert raw.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_judgments_indexed_by_routing(conn):
    assert ("routed_to",) in _indexed_prefixes(conn, "judgments")


def test_variants_and_assets_track_last_observed_run(conn):
    _ad(conn)
    for table in ("variants", "assets"):
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        assert "last_observed_run" in cols
        assert ("last_observed_run",) in _fk_columns(conn, table)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO variants (variant_id, record_id, version_index, last_observed_run) "
            "VALUES ('linkedin:1#v0', 'linkedin:1', 0, 'no-such-run')"
        )


def test_ad_pages_one_link_per_variant_kind_and_card(conn):
    _ad(conn)
    conn.execute(
        "INSERT INTO variants (variant_id, record_id, version_index) VALUES ('linkedin:1#v0', 'linkedin:1', 0)"
    )
    for i in range(2):
        conn.execute(
            "INSERT INTO assets (asset_id, record_id, variant_id, kind, position) "
            "VALUES (?, 'linkedin:1', 'linkedin:1#v0', 'carousel_card', ?)",
            (f"linkedin:1#v0/a{i}", i),
        )
    insert = "INSERT INTO ad_pages (record_id, variant_id, asset_id, link_kind) VALUES ('linkedin:1', 'linkedin:1#v0', ?, ?)"
    conn.execute(insert, (None, "destination"))
    conn.execute(insert, ("linkedin:1#v0/a0", "destination"))
    conn.execute(insert, ("linkedin:1#v0/a1", "destination"))
    conn.execute(insert, (None, "lead_form"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (None, "destination"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("linkedin:1#v0/a0", "destination"))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, ("linkedin:1#v0/a9", "destination"))


def test_current_views_follow_the_newest_observation(conn):
    _run(conn, "r1")
    _run(conn, "r2")
    _ad(conn)
    conn.execute("UPDATE ads SET last_observed_run = 'r2', last_collected_at = 't2'")
    rows = [("linkedin:1#v0", 0, "r2", "t2"), ("linkedin:1#v1", 1, "r2", "t1"), ("linkedin:1#v2", 2, "r1", "t2")]
    for vid, i, run, at in rows:
        conn.execute(
            "INSERT INTO variants (variant_id, record_id, version_index, last_observed_run, last_collected_at) "
            "VALUES (?, 'linkedin:1', ?, ?, ?)", (vid, i, run, at),
        )
        conn.execute(
            "INSERT INTO assets (asset_id, record_id, variant_id, kind, position, last_observed_run, last_collected_at) "
            "VALUES (?, 'linkedin:1', ?, 'image', 0, ?, ?)", (f"{vid}/a0", vid, run, at),
        )
    assert [r[0] for r in conn.execute("SELECT variant_id FROM current_variants")] == ["linkedin:1#v0"]
    assert [r[0] for r in conn.execute("SELECT asset_id FROM current_assets")] == ["linkedin:1#v0/a0"]
