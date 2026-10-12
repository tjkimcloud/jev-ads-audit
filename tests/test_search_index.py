"""Keyword search, local half: the FTS5 text index, query escaping and candidate selection."""

from __future__ import annotations

import pytest

from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.search import index
from adsaudit.search.index import (
    fts_expression,
    fts_ranked,
    index_is_stale,
    load_units,
    query_terms,
    refresh_text_index,
    select_candidates,
)
from tests.search_data import add_ad


@pytest.fixture
def conn(tmp_path):
    with database(tmp_path / "audit.db") as c:
        yield c


def _indexed(conn) -> dict[str, str]:
    return {r["unit_id"]: r["text"] for r in conn.execute("SELECT unit_id, text FROM ad_text_fts")}


HOSTILE = [
    'credit"',
    '"credit limits',
    "NEAR(credit limits",
    "NEAR(credit, 2)",
    "credit*",
    "*credit",
    "-limits",
    "credit -limits",
    "credit AND OR NOT limits",
    "credit:limits",
    "text: credit",
    "unit_id:x OR 1",
    "^credit",
    "{text unit_id}: credit",
    "(credit) + (limits)",
    "'); DROP TABLE ads; --",
    "crédit límits",
    "kredit 🚀 limits",
    "信用 限度",
    "credit\x00limits",
    "a" * 500,
]


@pytest.mark.parametrize("query", HOSTILE)
def test_hostile_queries_never_break_the_match_expression(conn, query):
    add_ad(conn, "linkedin:1", body="No credit limits, ever.")
    refresh_text_index(conn)
    expr = fts_expression(query)
    conn.execute("SELECT unit_id FROM ad_text_fts WHERE ad_text_fts MATCH ?", (expr,)).fetchall()
    fts_ranked(conn, query)  # the public path too
    assert conn.execute("SELECT COUNT(*) FROM ads").fetchone()[0] == 1


@pytest.mark.parametrize("query", ["", "   ", '"', "***", '"" -- ()', "\x00\x01"])
def test_a_query_without_words_is_a_user_error(query):
    with pytest.raises(UserError, match="no searchable words"):
        fts_expression(query)


def test_query_terms_drop_stopwords_but_keep_a_lone_stopword():
    assert query_terms("The credit limits for teams") == ["credit", "limits", "teams"]
    assert query_terms("for") == ["for"]
    assert query_terms("Credit CREDIT credit") == ["credit"]


def test_query_terms_are_normalised_before_tokenising():
    # Decomposed accents and dotted capitals stay one word instead of splitting into fragments.
    assert query_terms("cre\u0301dit li\u0301mits") == ["credit", "limits"]
    assert query_terms("\u0130stanbul") == ["istanbul"]
    assert query_terms("\uff23\uff52\uff45\uff44\uff49\uff54") == ["credit"]  # fullwidth


def test_expression_shape_quotes_every_term_with_prefix_and_a_phrase():
    assert fts_expression("credit limits") == '"credit limits" OR "credit"* OR "limits"*'
    assert fts_expression("credit") == '"credit"*'


def test_diacritics_and_case_are_folded(conn):
    unit = add_ad(conn, "linkedin:1", body="NO CREDIT LIMITS")
    refresh_text_index(conn)
    assert [u for u, _ in fts_ranked(conn, "crédit")] == [unit]


def test_prefix_matching(conn):
    unit = add_ad(conn, "linkedin:1", body="Unlimited exports for every rep")
    refresh_text_index(conn)
    assert [u for u, _ in fts_ranked(conn, "export")] == [unit]


def test_the_exact_phrase_ranks_above_scattered_words(conn):
    scattered = add_ad(conn, "linkedin:1", body="Limits on seats. Credit for referrals. Some other words here.")
    phrase = add_ad(conn, "linkedin:2", body="No credit limits. Some other words here and there.")
    refresh_text_index(conn)
    assert [u for u, _ in fts_ranked(conn, "credit limits")] == [phrase, scattered]


def test_index_holds_current_variants_with_deduplicated_text(conn):
    unit = add_ad(
        conn, "linkedin:1",
        headline="No credit limits", body="Export every contact.", description="no credit limits",
        cta="Learn more", cards=("Card one", "Card one", "Card two"), ocr=("Image words",),
    )
    old = add_ad(conn, "linkedin:2", body="Old copy")
    conn.execute(
        "UPDATE variants SET last_collected_at = '2026-01-01T00:00:00+00:00' WHERE variant_id = ?", (old,)
    )
    add_ad(conn, "linkedin:3")  # no text at all: nothing to index
    assert refresh_text_index(conn) == 1
    rows = _indexed(conn)
    assert list(rows) == [unit]
    assert rows[unit].split("\n") == ["No credit limits", "Export every contact.", "Learn more", "Card one", "Card two", "Image words"]
    brand, platform = conn.execute("SELECT brand, platform FROM ad_text_fts").fetchone()
    assert (brand, platform) == ("Globex Leads", "linkedin")


def test_staleness_is_detected_and_refresh_clears_it(conn):
    assert index_is_stale(conn)  # never built
    add_ad(conn, "linkedin:1", body="first")
    refresh_text_index(conn)
    assert not index_is_stale(conn)
    add_ad(conn, "linkedin:2", body="second")
    assert index_is_stale(conn)
    refresh_text_index(conn)
    assert not index_is_stale(conn)
    assert len(_indexed(conn)) == 2
    # A newer observation of an existing ad (new run, new collected_at) is stale too.
    conn.execute("INSERT INTO runs VALUES ('r2', 'acme-demo', 'competitor', 'succeeded', 'x', 'x', '0', '{}')")
    conn.execute("UPDATE ads SET last_observed_run = 'r2' WHERE record_id = 'linkedin:1'")
    assert index_is_stale(conn)


def test_small_corpus_makes_every_unit_a_candidate(conn):
    units = [add_ad(conn, f"linkedin:{i}", body=f"copy number {i}") for i in range(5)]
    add_ad(conn, "linkedin:9", body="credit limits")
    refresh_text_index(conn)
    corpus = load_units(conn)
    candidates, mode = select_candidates(conn, "credit limits", corpus)
    assert mode == "all"
    assert set(candidates) == set(units) | {"linkedin:9#v0"}
    assert candidates[0] == "linkedin:9#v0"  # keyword hits first


def test_large_corpus_uses_the_fts_top_n(conn, monkeypatch):
    monkeypatch.setattr(index, "SMALL_CORPUS_MAX", 3)
    monkeypatch.setattr(index, "FTS_TOP_N", 2)
    best = add_ad(conn, "linkedin:1", body="credit limits credit limits")
    second = add_ad(conn, "linkedin:2", body="credit limits and many other words in this ad copy here")
    add_ad(conn, "linkedin:3", body="credit somewhere in a long sentence with plenty of other words too")
    for i in range(4, 8):
        add_ad(conn, f"linkedin:{i}", body="unrelated copy")
    refresh_text_index(conn)
    candidates, mode = select_candidates(conn, "credit limits", load_units(conn))
    assert mode == "fts"
    assert candidates == [best, second]


def test_filters(conn):
    acme = add_ad(conn, "linkedin:1", brand="Acme Data", body="credit")
    globex_li = add_ad(conn, "linkedin:2", brand="Globex Leads", body="credit")
    globex_meta = add_ad(conn, "meta:3", brand="Globex Leads", platform="meta", body="credit")
    refresh_text_index(conn)
    assert set(load_units(conn)) == {acme, globex_li, globex_meta}
    assert set(load_units(conn, brand="Globex Leads")) == {globex_li, globex_meta}
    assert set(load_units(conn, platform="meta")) == {globex_meta}
    assert set(load_units(conn, competitors_only=True)) == {globex_li, globex_meta}
    assert load_units(conn)[acme].is_subject is True


def test_no_jev_mode_takes_keyword_hits_only(conn):
    hit = add_ad(conn, "linkedin:1", body="credit limits")
    add_ad(conn, "linkedin:2", body="nothing relevant")
    refresh_text_index(conn)
    candidates, mode = select_candidates(conn, "credit limits", load_units(conn), keyword_only=True)
    assert (candidates, mode) == ([hit], "keyword")
