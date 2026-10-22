"""Concept grouping: the same creative repeated under several library IDs becomes one concept.

Fictional brands only (the Acme demo cast); no network.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest

from adsaudit.db.connection import database
from adsaudit.stages import concepts as cmod
from tests.search_data import add_ad, add_run, write_workspace

OLD_RUN = "20260101T000000000000Z-dddddd"
FICTIONAL_BRANDS = {"Acme Data", "Globex Leads", "Initech Intel"}

BASE = (
    "Your reps waste hours every week chasing stale contacts that bounce. Our verified data keeps every "
    "record fresh, so your team spends its time selling instead of cleaning spreadsheets. Connect it to "
    "the tools you already use and see the difference in your pipeline before the end of the quarter."
)
# One word changed in a long text: near-duplicate (Jaccard of 3-shingles well above 0.85).
NEAR = BASE.replace("hours", "days")
OTHER = "Meet our team at the spring trade show in booth twelve and get a free coffee on us."


@pytest.fixture
def db(tmp_path):
    root = write_workspace(tmp_path / "ws")
    with database(root / "audit.db") as conn:
        yield conn


def _ad(conn, rid, *, brand="Globex Leads", platform="linkedin", run="20261003T000000000000Z-aaaaaa", **kw):
    return add_ad(conn, rid, brand=brand, platform=platform, run_id=run, **kw)


def _image(conn, unit: str, phash: str | None, position: int = 0, kind: str = "image") -> None:
    record = unit.split("#")[0]
    run, collected = conn.execute(
        "SELECT last_observed_run, last_collected_at FROM ads WHERE record_id = ?", (record,)).fetchone()
    conn.execute(
        "INSERT INTO assets (asset_id, record_id, variant_id, kind, position, phash, last_observed_run, "
        "last_collected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (f"{unit}/a{position}", record, unit, kind, position, phash, run, collected))


def _groups(conn) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for r in conn.execute("SELECT variant_id, concept_id FROM variant_concepts"):
        out.setdefault(r[1], set()).add(r[0])
    return out


def _concept_of(conn, unit):
    return conn.execute("SELECT concept_id FROM variant_concepts WHERE variant_id = ?", (unit,)).fetchone()[0]


# --- text helpers --------------------------------------------------------------------------------


def test_normalised_text_drops_case_urls_tracking_and_placeholders():
    a = cmod.concept_text("Hello  World", "Visit https://globex-leads.example/x?utm_source=li now %FIRST_NAME%!",
                          "Learn more")
    b = cmod.concept_text("ＨＥＬＬＯ world", "visit   www.globex-leads.example/y now !", "LEARN MORE")
    assert a == b
    assert "http" not in a and "%" not in a and "utm" not in a


def test_jaccard_and_hamming():
    assert cmod.jaccard(cmod.shingles(BASE), cmod.shingles(BASE)) == 1.0
    assert cmod.jaccard(cmod.shingles(BASE), cmod.shingles(OTHER)) < 0.2
    assert cmod.hamming("0000000000000000", "00000000000000ff") == 8
    assert cmod.hamming("ffffffffffffffff", "0000000000000000") == 64


# --- grouping ------------------------------------------------------------------------------------


def test_exact_duplicates_grouped_with_earliest_representative(db):
    late = _ad(db, "linkedin:11", body=BASE, headline="Stop chasing", cta="Learn more",
               run="20261005T000000000000Z-bbbbbb")
    early = _ad(db, "linkedin:12", body=BASE.upper() + "  https://globex-leads.example/?utm_campaign=x",
                headline="stop  chasing", cta="Learn more", run="20261001T000000000000Z-cccccc")
    other = _ad(db, "linkedin:13", body=OTHER)
    report = cmod.build_concepts(db)
    assert report.variants == 3 and report.concepts == 2
    assert _concept_of(db, late) == _concept_of(db, early) != _concept_of(db, other)
    row = db.execute("SELECT * FROM concepts WHERE concept_id = ?", (_concept_of(db, late),)).fetchone()
    assert row["size"] == 2 and row["method"] == "exact" and row["representative_variant_id"] == early
    assert row["brand"] == "Globex Leads" and row["platform"] == "linkedin"
    single = db.execute("SELECT * FROM concepts WHERE concept_id = ?", (_concept_of(db, other),)).fetchone()
    assert single["size"] == 1 and single["method"] == "single" and single["representative_variant_id"] == other


def test_near_duplicates_grouped(db):
    assert cmod.jaccard(cmod.shingles(cmod.concept_text(None, BASE, None)),
                        cmod.shingles(cmod.concept_text(None, NEAR, None))) >= cmod.JACCARD_MIN
    a = _ad(db, "linkedin:21", body=BASE)
    b = _ad(db, "linkedin:22", body=NEAR)
    cmod.build_concepts(db)
    cid = _concept_of(db, a)
    assert cid == _concept_of(db, b)
    assert db.execute("SELECT method FROM concepts WHERE concept_id = ?", (cid,)).fetchone()[0] == "near"


def test_transitive_grouping_via_union_find(db):
    a = _ad(db, "linkedin:31", body=BASE)
    b = _ad(db, "linkedin:32", body=NEAR)
    c = _ad(db, "linkedin:33", body=NEAR)  # exact with b
    cmod.build_concepts(db)
    assert len({_concept_of(db, u) for u in (a, b, c)}) == 1


def test_different_brands_or_platforms_never_grouped(db):
    a = _ad(db, "linkedin:41", brand="Globex Leads", body=BASE)
    b = _ad(db, "linkedin:42", brand="Initech Intel", body=BASE)
    c = _ad(db, "meta:43", brand="Globex Leads", platform="meta", body=BASE)
    cmod.build_concepts(db)
    assert len({_concept_of(db, u) for u in (a, b, c)}) == 3


def test_image_distance_gates_near_duplicates(db):
    a = _ad(db, "linkedin:51", body=BASE)
    b = _ad(db, "linkedin:52", body=NEAR)
    c = _ad(db, "linkedin:53", body=NEAR + " Today.")
    _image(db, a, "0000000000000000")
    _image(db, b, "00000000000000ff")  # 8 bits away: same picture, re-encoded
    _image(db, c, "ffffffffffffffff")  # a different picture
    cmod.build_concepts(db)
    assert _concept_of(db, a) == _concept_of(db, b)
    assert _concept_of(db, c) != _concept_of(db, a)


def test_image_without_hash_and_logos_do_not_gate(db):
    a = _ad(db, "linkedin:61", body=BASE)
    b = _ad(db, "linkedin:62", body=NEAR)
    _image(db, a, "0000000000000000")
    _image(db, b, None)  # media stage hasn't hashed it yet
    _image(db, b, "ffffffffffffffff", position=9, kind="logo")
    cmod.build_concepts(db)
    assert _concept_of(db, a) == _concept_of(db, b)


def test_empty_or_cta_only_text_is_not_grouped(db):
    a = _ad(db, "linkedin:71", cta="Learn more")
    b = _ad(db, "linkedin:72", cta="Learn more")
    c = _ad(db, "linkedin:73")
    d = _ad(db, "linkedin:74")
    cmod.build_concepts(db)
    assert len({_concept_of(db, u) for u in (a, b, c, d)}) == 4


def test_ids_deterministic_and_rerun_stable(db):
    a = _ad(db, "linkedin:81", body=BASE)
    b = _ad(db, "linkedin:82", body=BASE)
    _ad(db, "linkedin:83", body=OTHER)
    cmod.build_concepts(db)
    first = {r[0]: r[1] for r in db.execute("SELECT variant_id, concept_id FROM variant_concepts")}
    concepts_first = [tuple(r) for r in db.execute("SELECT * FROM concepts ORDER BY concept_id")]
    expected = hashlib.sha256("\n".join(sorted([a, b])).encode()).hexdigest()[:16]
    assert first[a] == expected
    cmod.build_concepts(db)
    assert {r[0]: r[1] for r in db.execute("SELECT variant_id, concept_id FROM variant_concepts")} == first
    assert [tuple(r) for r in db.execute("SELECT * FROM concepts ORDER BY concept_id")] == concepts_first


def test_only_current_variants_get_concepts(db):
    unit = _ad(db, "linkedin:91", body=BASE)
    db.execute(
        "INSERT INTO variants (variant_id, record_id, version_index, body, last_observed_run, last_collected_at) "
        "VALUES ('linkedin:91#v1', 'linkedin:91', 1, ?, ?, '2026-01-01T00:00:00+00:00')", (BASE, add_run(db, OLD_RUN)))
    cmod.build_concepts(db)
    assert [r[0] for r in db.execute("SELECT variant_id FROM variant_concepts")] == [unit]


def test_concept_map_falls_back_to_singletons(db):
    a = _ad(db, "linkedin:95", body=BASE)
    b = _ad(db, "linkedin:96", body=BASE)
    assert cmod.concept_map(db) == {}
    cmod.build_concepts(db)
    cm = cmod.concept_map(db)
    assert cm[a] == cm[b] and cm[a].representative == a


# --- CLI and pipeline ----------------------------------------------------------------------------


def test_concepts_command_and_run_stage(tmp_path, capsys, monkeypatch):
    from adsaudit import cli
    from adsaudit.stages.runner import parse_stages

    monkeypatch.chdir(tmp_path)
    root = write_workspace(tmp_path / "ws")
    with database(root / "audit.db") as conn:
        _ad(conn, "linkedin:1", body=BASE)
        _ad(conn, "linkedin:2", body=BASE)
    assert cli.main(["-w", str(root), "concepts"]) == 0
    out = capsys.readouterr().out
    assert "2 current variants" in out and "1 concept" in out and "Globex Leads" in out
    assert parse_stages("judge,concepts,elements") == ("elements", "concepts", "judge")
    assert cli.main(["-w", str(root), "run", "--stages", "concepts"]) == 0
    assert "concepts:" in capsys.readouterr().out


# --- guard ---------------------------------------------------------------------------------------


def test_fixtures_use_fictional_names_only():
    text = Path(__file__).read_text(encoding="utf-8")
    brands = set(re.findall(r'brand="([A-Za-z][^"]*)"', text))
    assert brands and brands <= FICTIONAL_BRANDS
    for host in re.findall(r"https?://([^/\"?#\s]+)", text):
        assert host.endswith(".example") or host == "example.invalid", host
