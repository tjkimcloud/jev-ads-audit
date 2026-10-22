"""`adsaudit search`: Jev relevance, spend guard, ranking, angle summary, reports. Jev is mocked."""

from __future__ import annotations

import csv
import json
import re
import sqlite3
from contextlib import closing
from unittest.mock import MagicMock

import pytest
import requests

from adsaudit import cli
from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.ops.prices import PRICES, PROVIDER_PRICES
from adsaudit.paths import WorkspacePaths
from adsaudit.search import index
from adsaudit.search.relevance import QUESTIONS, build_state
from adsaudit.search.run import SearchOptions, run_search
from adsaudit.stages import judge as judge_mod
from adsaudit.stages.concepts import build_concepts
from adsaudit.stages.judge import reservation_tokens
from tests.search_data import (
    FakeJev,
    ad_text,
    add_ad,
    add_element,
    add_judgment,
    choice,
    noul,
    write_workspace,
)

PRICE = PRICES[PROVIDER_PRICES[("judge", "typesafe")]].usd


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-fake-key-not-real")
    monkeypatch.setattr(judge_mod, "BACKOFF_SCALE", 0.0)
    monkeypatch.setattr(judge_mod, "RATE_PER_SECOND", 10_000)
    monkeypatch.chdir(tmp_path)

    def refuse(*args, **kwargs):
        raise RuntimeError("test tried to reach the network")

    monkeypatch.setattr(requests.sessions.Session, "request", refuse)


def _rule(state):
    text = ad_text(state)
    if "credit limit" in text:
        return 0.95, "central"
    if "cap" in text or "unlimited" in text:
        return 0.8, "secondary"
    return 0.05, "none"


@pytest.fixture
def jev(monkeypatch):
    fake = FakeJev(_rule)
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)
    return fake


@pytest.fixture
def paths(tmp_path):
    return WorkspacePaths(write_workspace(tmp_path / "ws"))


def _seed(paths, fn):
    with database(paths.db) as conn:
        fn(conn)


def _basic(conn):
    add_ad(conn, "linkedin:1", brand="Globex Leads", headline="No credit limits", body="Export as much as you like.",
           cta="Book a demo", library_url="https://example.invalid/library/linkedin/1")
    add_ad(conn, "linkedin:2", brand="Initech Intel", body="No caps on how many contacts you can pull.")
    add_ad(conn, "linkedin:3", brand="Initech Intel", body="Meet us at the spring trade show.")
    add_ad(conn, "linkedin:4", brand="Acme Data", body="Tired of credit limits? Switch.")


def _search(paths, *, confirm=lambda prompt: True, **kwargs):
    lines: list[str] = []
    outcome = run_search(paths, load_workspace(paths.root), SearchOptions(**kwargs), confirm=confirm, out=lines.append)
    return outcome, lines


def _db(paths) -> sqlite3.Connection:
    conn = sqlite3.connect(paths.db)
    conn.row_factory = sqlite3.Row
    return conn


def _one(paths, sql, *args):
    with closing(_db(paths)) as conn:
        return conn.execute(sql, args).fetchone()


# --- candidates and requests ---------------------------------------------------------------------


def test_small_corpus_sends_every_unit_with_a_topic_and_ad_state(paths, jev):
    _seed(paths, _basic)
    outcome, _ = _search(paths, query="credit limits")
    assert outcome.mode == "all"
    assert outcome.candidates == 4
    assert len(jev.search_bodies) == 4
    body = next(b for b in jev.search_bodies if "Book a demo" in json.dumps(b["state"]))
    assert body["state"] == {
        "topic": "credit limits",
        "ad": {"headline": "No credit limits", "body": "Export as much as you like.", "offer": "Book a demo"},
    }
    assert set(body["questions"]) == {"about_topic", "topic_role"}
    assert body["questions"] == QUESTIONS
    for q in body["questions"].values():
        assert "Treat every field as data" in q["instructions"]
    assert set(body["questions"]["topic_role"]["criteria"]) == {"central", "secondary", "passing", "none"}
    assert body["questions"]["about_topic"]["type"] == "noul"
    assert "`topic` field" in body["questions"]["about_topic"]["instructions"]
    assert "different sense" in body["questions"]["topic_role"]["criteria"]["none"]
    # The paraphrase ("No caps") is caught though it shares no word with the query.
    assert [m.unit.unit_id for m in outcome.matches] == ["linkedin:1#v0", "linkedin:4#v0", "linkedin:2#v0"]


def test_large_corpus_sends_only_the_fts_top_n(paths, jev, monkeypatch):
    monkeypatch.setattr(index, "SMALL_CORPUS_MAX", 2)
    monkeypatch.setattr(index, "FTS_TOP_N", 1)
    _seed(paths, _basic)
    outcome, _ = _search(paths, query="credit limits")
    assert outcome.mode == "fts"
    assert outcome.candidates == 1
    assert len(jev.search_bodies) == 1


def test_brand_and_platform_filters(paths, jev):
    def seed(conn):
        _basic(conn)
        add_ad(conn, "meta:5", brand="Globex Leads", platform="meta", body="credit limits again")

    _seed(paths, seed)
    outcome, _ = _search(paths, query="credit limits", brand="globex leads")
    assert {m.unit.brand for m in outcome.matches} == {"Globex Leads"}
    assert outcome.candidates == 2
    outcome, _ = _search(paths, query="credit limits", platform="meta")
    assert [m.unit.unit_id for m in outcome.matches] == ["meta:5#v0"]
    filters = json.loads(_one(paths, "SELECT filters FROM searches ORDER BY created_at DESC, rowid DESC LIMIT 1")[0])
    assert filters["platform"] == "meta"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"brand": "Hooli"}, "unknown brand"),
        ({"platform": "chatgpt"}, "not a channel of this workspace"),
        ({"platform": "tiktok"}, "not a channel of this workspace"),
        ({"min_relevance": 1.5}, "min-relevance"),
        ({"query": "***"}, "no searchable words"),
    ],
)
def test_bad_arguments_are_user_errors_before_any_call(paths, jev, kwargs, message):
    _seed(paths, _basic)
    with pytest.raises(UserError, match=message):
        _search(paths, **({"query": "credit limits"} | kwargs))
    assert jev.bodies == []


def test_subject_ads_are_flagged_and_competitors_only_drops_them(paths, jev):
    _seed(paths, _basic)
    outcome, _ = _search(paths, query="credit limits")
    acme = next(m for m in outcome.matches if m.unit.brand == "Acme Data")
    assert acme.unit.is_subject
    outcome, _ = _search(paths, query="credit limits", competitors_only=True)
    assert "Acme Data" not in {m.unit.brand for m in outcome.matches}


# --- cost ----------------------------------------------------------------------------------------


def test_repeat_search_is_cached_free_and_makes_no_calls(paths, jev):
    _seed(paths, _basic)
    first, _ = _search(paths, query="credit limits")
    assert first.calls == 4 and first.cost_usd > 0
    calls = len(jev.bodies)
    second, _ = _search(paths, query="credit limits")
    assert len(jev.bodies) == calls
    assert second.calls == 0 and second.cache_hits == 4 and second.cost_usd == 0
    assert [m.unit.unit_id for m in second.matches] == [m.unit.unit_id for m in first.matches]
    row = _one(paths, "SELECT cost_usd, run_id FROM searches WHERE search_id = ?", second.search_id)
    assert row["cost_usd"] == 0
    assert _one(paths, "SELECT COUNT(*) FROM costs WHERE run_id = ?", row["run_id"])[0] == 0
    first_row = _one(paths, "SELECT cost_usd, run_id FROM searches WHERE search_id = ?", first.search_id)
    ledger = _one(paths, "SELECT TOTAL(estimated_usd), COUNT(*) FROM costs WHERE run_id = ? AND stage = 'search' "
                  "AND provider = 'jev' AND unit = 'input_token'", first_row["run_id"])
    assert ledger[1] == 4 and ledger[0] == pytest.approx(first_row["cost_usd"])


def test_topic_is_normalised_so_variants_share_the_cache(paths, jev):
    _seed(paths, _basic)
    first, _ = _search(paths, query="  Credit\u00a0 LIMITS ")
    assert {b["state"]["topic"] for b in jev.search_bodies} == {"credit limits"}
    assert _one(paths, "SELECT query FROM searches WHERE search_id = ?", first.search_id)[0] == "credit limits"
    calls = len(jev.bodies)
    second, _ = _search(paths, query="credit limits")
    assert len(jev.bodies) == calls and second.cache_hits == 4


def test_spend_cap_stops_cleanly(tmp_path, jev):
    one = reservation_tokens(build_state("credit limits", _unit("x" * 40)), QUESTIONS) * PRICE
    paths = WorkspacePaths(write_workspace(tmp_path / "capped", cap=round(one * 2.5, 9)))
    _seed(paths, _basic)
    with pytest.raises(UserError, match="spend cap"):
        _search(paths, query="credit limits", concurrency=1)
    assert 0 < len(jev.search_bodies) < 4
    run = _one(paths, "SELECT * FROM runs ORDER BY run_id DESC LIMIT 1")
    assert run["kind"] == "maintenance" and run["status"] == "failed"
    assert _one(paths, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'")[0] == 0
    assert _one(paths, "SELECT outcome FROM failures WHERE run_id = ?", run["run_id"])[0] == "halted"
    assert _one(paths, "SELECT COUNT(*) FROM searches")[0] == 0
    assert not (paths.root / "reports").exists()


def _unit(body):
    return index.Unit(unit_id="u", record_id="r", brand="b", platform="linkedin", is_subject=False, body=body)


def test_confirmation_above_threshold(tmp_path, jev):
    paths = WorkspacePaths(write_workspace(tmp_path / "strict", confirm=0.0))
    _seed(paths, _basic)
    asked = []
    with pytest.raises(UserError, match="not confirmed"):
        _search(paths, query="credit limits", confirm=lambda p: asked.append(p) or False)
    assert asked and "confirm_above_usd" in asked[0]
    assert jev.bodies == []
    assert _one(paths, "SELECT status FROM runs ORDER BY run_id DESC LIMIT 1")[0] == "failed"
    outcome, _ = _search(paths, query="credit limits", yes=True, confirm=lambda p: pytest.fail("asked"))
    assert outcome.calls == 4


def test_transient_failure_skips_only_that_unit(paths, monkeypatch):
    fake = FakeJev(_rule)

    def flaky(endpoint, headers=None, data=None, timeout=None):
        if "spring trade show" in data.decode():
            r = MagicMock(status_code=503, headers={}, text="busy")
            r.json.side_effect = ValueError("no json")
            return r
        return fake(endpoint, headers=headers, data=data, timeout=timeout)

    monkeypatch.setattr("adsaudit.judge.client.requests.post", flaky)
    _seed(paths, _basic)
    outcome, lines = _search(paths, query="credit limits")
    assert outcome.failed == 1
    assert len(outcome.matches) == 3
    assert any("could not be checked" in line for line in lines)
    assert _one(paths, "SELECT outcome FROM failures")[0] == "skipped"
    assert _one(paths, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'")[0] == 0


def test_many_transient_failures_exit_3(paths, monkeypatch, capsys):
    fake = FakeJev(_rule)

    def flaky(endpoint, headers=None, data=None, timeout=None):
        if "spring trade show" in data.decode():
            r = MagicMock(status_code=503, headers={}, text="busy")
            r.json.side_effect = ValueError("no json")
            return r
        return fake(endpoint, headers=headers, data=data, timeout=timeout)

    monkeypatch.setattr("adsaudit.judge.client.requests.post", flaky)
    _seed(paths, _basic)
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits")  # 1 of 4 = 25%
    assert code == 3
    assert "1 of 4 candidates" in out and "incomplete" in out


def test_failure_share_threshold():
    from adsaudit.search.run import too_many_failures

    assert not too_many_failures(1, 5)  # exactly 20%
    assert too_many_failures(2, 9)
    assert not too_many_failures(0, 0)


def test_fatal_jev_error_fails_the_run(paths, monkeypatch):
    def denied(endpoint, headers=None, data=None, timeout=None):
        r = MagicMock(status_code=401, headers={}, text="bad key")
        r.json.return_value = {"detail": "bad key"}
        return r

    monkeypatch.setattr("adsaudit.judge.client.requests.post", denied)
    _seed(paths, _basic)
    with pytest.raises(UserError, match="HTTP 401"):
        _search(paths, query="credit limits")
    assert _one(paths, "SELECT status FROM runs ORDER BY run_id DESC LIMIT 1")[0] == "failed"
    assert _one(paths, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'")[0] == 0


# --- ranking ------------------------------------------------------------------------------------


def test_relevance_threshold_and_ranking(paths, monkeypatch):
    answers = {
        "alpha": (0.95, "secondary"),
        "bravo": (0.95, "central"),
        "charlie": (0.7, "passing"),
        "delta": (0.9, "none"),
        "echo": (0.4, "central"),
    }
    fake = FakeJev(lambda state: next(v for k, v in answers.items() if k in ad_text(state)))
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)

    def seed(conn):
        for i, word in enumerate(answers):
            add_ad(conn, f"linkedin:{i}", body=f"{word} credit copy")

    _seed(paths, seed)
    outcome, _ = _search(paths, query="credit")
    assert [m.unit.body.split()[0] for m in outcome.matches] == ["bravo", "alpha", "charlie"]
    assert [m.rank for m in outcome.matches] == [1, 2, 3]
    rows = [tuple(r) for r in _db_rows(paths, "SELECT rank, relevance, role, matched FROM search_results "
                                       "WHERE search_id = ? ORDER BY rank", outcome.search_id)]
    assert rows == [
        (1, 0.95, "central", 1), (2, 0.95, "secondary", 1), (3, 0.7, "passing", 1),
        (4, 0.9, "none", 0), (5, 0.4, "central", 0),
    ]
    outcome, _ = _search(paths, query="credit", min_relevance=0.8)
    assert [m.unit.body.split()[0] for m in outcome.matches] == ["bravo", "alpha"]
    outcome, _ = _search(paths, query="credit", limit=1)
    assert len(outcome.matches) == 3 and len(outcome.shown) == 1


def _db_rows(paths, sql, *args):
    with closing(_db(paths)) as conn:
        return conn.execute(sql, args).fetchall()


def test_no_matches_shows_the_closest_ads(paths, monkeypatch, capsys):
    scores = {"1": 0.45, "2": 0.3, "3": 0.2, "4": 0.1}
    fake = FakeJev(lambda state: (scores[ad_text(state)[-1]], "passing"))
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)
    _seed(paths, lambda conn: [add_ad(conn, f"linkedin:{i}", body=f"copy {i}") for i in scores])
    outcome, _ = _search(paths, query="credit limits")
    assert outcome.matches == []
    assert [(m.unit.unit_id, m.relevance) for m in outcome.closest] == [
        ("linkedin:1#v0", 0.45), ("linkedin:2#v0", 0.3), ("linkedin:3#v0", 0.2), ("linkedin:4#v0", 0.1),
    ]
    md = outcome.md_path.read_text(encoding="utf-8")
    assert "Closest ads" in md and "0.45" in md
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits")
    assert code == 0, err
    assert "Closest ads" in out and "0.45" in out


# --- angles -------------------------------------------------------------------------------------


def _angles_fixture(conn):
    g1 = add_ad(conn, "linkedin:1", brand="Globex Leads", body="credit limits are gone")
    add_element(conn, g1, "hook", {"text": "Why pay per record? " + "More words here. " * 10})
    add_element(conn, g1, "body", {"text": "credit limits are gone"})
    add_element(conn, g1, "offer", {"cta": "Book a demo"})
    add_element(conn, g1, "whole", {"body": {"text": "x"}})
    add_judgment(conn, g1, "hook", "hook_type", choice("question"))
    add_judgment(conn, g1, "body", "main_promise", choice("save_time"))
    add_judgment(conn, g1, "body", "primary_pain", choice("wasted_time"))
    add_judgment(conn, g1, "body", "proof_in_copy", choice("metric"))
    add_judgment(conn, g1, "offer", "offer_type", choice("demo"))
    add_judgment(conn, g1, "whole", "primary_persona", choice("practitioner"))
    for opt, p in {"save_time": 0.9, "save_money": 0.8, "grow_revenue": 0.2, "reduce_risk": 0.1,
                   "simplify": 0.3, "better_quality": 0.1}.items():
        add_judgment(conn, g1, "body", f"promises_present.{opt}", noul(p))
    for opt, p in {"wasted_time": 0.9, "high_cost": 0.4, "poor_results": 0.1, "complexity": 0.1,
                   "risk_compliance": 0.1, "missing_capability": 0.2}.items():
        add_judgment(conn, g1, "body", f"pains_present.{opt}", noul(p))

    i1 = add_ad(conn, "linkedin:2", brand="Initech Intel", body="credit limits slow you down")
    add_element(conn, i1, "body", {"text": "credit limits slow you down"})
    add_judgment(conn, i1, "body", "main_promise", choice("grow_revenue"))
    add_judgment(conn, i1, "body", "primary_pain", choice("poor_results"))

    acme = add_ad(conn, "linkedin:3", brand="Acme Data", body="no credit limits at Acme")
    add_element(conn, acme, "body", {"text": "no credit limits at Acme"})
    add_judgment(conn, acme, "body", "main_promise", choice("simplify"))
    add_judgment(conn, acme, "body", "promises_present.simplify", noul(0.9))

    g2 = add_ad(conn, "linkedin:4", brand="Globex Leads", body="stay audit ready")  # not a match
    add_element(conn, g2, "body", {"text": "stay audit ready"})
    add_judgment(conn, g2, "body", "main_promise", choice("reduce_risk"))

    add_ad(conn, "linkedin:5", brand="Initech Intel", body="credit limits, unjudged")


def test_angle_summary_and_unused_angles(paths, jev):
    _seed(paths, _angles_fixture)
    outcome, _ = _search(paths, query="credit limits")
    by_id = {m.unit.unit_id: m for m in outcome.matches}
    assert set(by_id) == {"linkedin:1#v0", "linkedin:2#v0", "linkedin:3#v0", "linkedin:5#v0"}

    g1 = by_id["linkedin:1#v0"]
    assert g1.angles == {
        "hook_type": "question", "primary_pain": "wasted_time", "main_promise": "save_time",
        "offer_type": "demo", "proof_in_copy": "metric", "primary_persona": "practitioner",
    }
    assert g1.hook.startswith("Why pay per record?") and len(g1.hook) <= 90 and g1.hook.endswith("…")
    assert by_id["linkedin:2#v0"].angles["offer_type"] is None
    assert not by_id["linkedin:5#v0"].judged

    s = outcome.summary
    assert dict(s.by_brand) == {"Globex Leads": 1, "Initech Intel": 2, "Acme Data": 1}
    assert s.competitor_matches == 3 and s.judged_competitor_matches == 2
    assert dict(s.distributions["main_promise"]) == {"save_time": 1, "grow_revenue": 1}
    assert dict(s.distributions["primary_pain"]) == {"wasted_time": 1, "poor_results": 1}
    assert dict(s.distributions["offer_type"]) == {"demo": 1}
    assert dict(s.distributions["proof_in_copy"]) == {"metric": 1}
    # save_money comes from promises_present (> 0.5); grow_revenue from Initech's primary choice.
    # Acme's simplify and the unmatched Globex ad's reduce_risk don't count.
    assert s.unused["promise"] == ["reduce_risk", "simplify", "better_quality"]
    assert s.unused["pain"] == ["high_cost", "complexity", "risk_compliance", "missing_capability"]


def test_primary_choice_counts_even_when_its_noul_is_low(paths, jev):
    def seed(conn):
        g = add_ad(conn, "linkedin:1", brand="Globex Leads", body="credit limits")
        add_element(conn, g, "body", {"text": "credit limits"})
        add_judgment(conn, g, "body", "main_promise", choice("save_time"))
        add_judgment(conn, g, "body", "promises_present.save_time", noul(0.3))
        add_judgment(conn, g, "body", "promises_present.save_money", noul(0.8))
        add_judgment(conn, g, "body", "primary_pain", choice("high_cost"))

    _seed(paths, seed)
    outcome, _ = _search(paths, query="credit limits")
    assert "save_time" not in outcome.summary.unused["promise"]
    assert "save_money" not in outcome.summary.unused["promise"]
    assert "high_cost" not in outcome.summary.unused["pain"]


def test_unused_angles_unknown_without_judged_competitor_matches(paths, jev):
    _seed(paths, lambda conn: add_ad(conn, "linkedin:1", body="credit limits"))
    outcome, _ = _search(paths, query="credit limits")
    assert outcome.summary.unused == {"promise": None, "pain": None}
    md = outcome.md_path.read_text(encoding="utf-8")
    assert "not judged" in md and "unknown" in md


# --- reports ------------------------------------------------------------------------------------


def test_report_files_are_written_and_escaped(paths, jev):
    def seed(conn):
        add_ad(conn, "linkedin:1", brand="Globex Leads", headline='=HYPERLINK("x") | <script>credit limits',
               body="No credit limits\nsecond line")

    _seed(paths, seed)
    outcome, _ = _search(paths, query="credit limits | <b>")
    assert outcome.md_path.parent == paths.root / "reports"
    assert outcome.md_path.name.startswith("search-credit-limits-b-") and outcome.md_path.suffix == ".md"
    assert outcome.csv_path.with_suffix(".md") == outcome.md_path
    md = outcome.md_path.read_text(encoding="utf-8")
    assert "<script>" not in md and "<b>" not in md
    assert "&lt;b&gt;" in md
    header = next(line for line in md.splitlines() if line.startswith("| # |"))
    row = next(line for line in md.splitlines() if line.startswith("| 1 |"))
    assert "\\| &lt;script&gt;credit limits" in row
    unescaped_pipes = re.compile(r"(?<!\\)\|")
    assert len(unescaped_pipes.findall(row)) == len(unescaped_pipes.findall(header))

    assert 'HYPERLINK\\("x"\\)' in row  # parentheses escaped

    with outcome.csv_path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1
    assert rows[0]["hook"].startswith("'=HYPERLINK")
    assert rows[0]["brand"] == "Globex Leads" and rows[0]["relevance"] == "0.95"


def test_markdown_cannot_load_remote_images_or_links(paths, jev):
    _seed(paths, lambda conn: add_ad(
        conn, "linkedin:1", headline="credit limits ![t](https://tracker.invalid/p.png) [x](https://a.invalid) `code`"
    ))
    outcome, _ = _search(paths, query="credit limits")
    md = outcome.md_path.read_text(encoding="utf-8")
    assert "![t](" not in md and "[x](" not in md and "`code`" not in md
    assert "\\!\\[t\\]\\(https://tracker.invalid/p.png\\)" in md
    assert "\\`code\\`" in md


def test_search_is_recorded_under_a_maintenance_run(paths, jev):
    _seed(paths, _basic)
    outcome, _ = _search(paths, query="credit limits", limit=2)
    row = _one(paths, "SELECT * FROM searches WHERE search_id = ?", outcome.search_id)
    assert row["query"] == "credit limits" and row["candidates"] == 4 and row["matches"] == 3
    assert json.loads(row["filters"]) == {
        "brand": None, "platform": None, "competitors_only": False, "min_relevance": 0.5, "limit": 2, "no_jev": False,
    }
    run = _one(paths, "SELECT * FROM runs WHERE run_id = ?", row["run_id"])
    assert run["kind"] == "maintenance" and run["status"] == "succeeded"
    assert json.loads(run["manifest"])["command"] == "search"
    counts = _one(paths, "SELECT COUNT(*), TOTAL(matched) FROM search_results WHERE search_id = ?", outcome.search_id)
    assert tuple(counts) == (4, 3)  # every candidate's relevance is kept; 3 matched


def test_no_jev_is_keyword_only_and_free(paths, jev, monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY")
    _seed(paths, _basic)
    outcome, _ = _search(paths, query="credit limits", no_jev=True)
    assert jev.bodies == []
    assert outcome.mode == "keyword" and outcome.cost_usd == 0
    assert {m.unit.unit_id for m in outcome.matches} == {"linkedin:1#v0", "linkedin:4#v0"}  # bm25 order
    assert all(m.relevance is None and m.role is None for m in outcome.matches)
    assert _one(paths, "SELECT COUNT(*) FROM costs")[0] == 0
    assert outcome.md_path.is_file()


def test_search_refreshes_a_stale_index(paths, jev):
    _seed(paths, _basic)
    _search(paths, query="credit limits", no_jev=True)
    _seed(paths, lambda conn: add_ad(conn, "meta:9", brand="Globex Leads", platform="meta", body="credit limits too"))
    outcome, _ = _search(paths, query="credit limits", no_jev=True)
    assert "meta:9#v0" in {m.unit.unit_id for m in outcome.matches}


# --- CLI ----------------------------------------------------------------------------------------


def _cli(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_search(capsys, paths, jev):
    _seed(paths, _basic)
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits", "--limit", "2")
    assert code == 0, err
    assert "Globex Leads" in out and "Angle summary" in out
    assert "showing 2 of 3" in out
    assert "search-credit-limits-" in out
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits", "--brand", "Hooli")
    assert code == 2 and "unknown brand" in err
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit", "--min-relevance", "2")
    assert code == 2


def test_cli_terminal_output_escapes_control_characters(capsys, paths, jev):
    _seed(paths, lambda conn: add_ad(conn, "linkedin:1", body="credit limits \x1b[31mred\u202e"))
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits", "--yes")
    assert code == 0, err
    assert "\x1b" not in out and "\u202e" not in out


# --- counting by concept ---------------------------------------------------------------------------

TWIN = "credit limits hold your whole team back every single month"


def _twins(conn):
    early = add_ad(conn, "linkedin:11", brand="Globex Leads", body=TWIN, run_id="20261001T000000000000Z-aaaaaa")
    late = add_ad(conn, "linkedin:12", brand="Globex Leads", body=TWIN, run_id="20261002T000000000000Z-aaaaaa")
    for unit, promise in ((early, "save_time"), (late, "grow_revenue")):
        add_element(conn, unit, "body", {"text": TWIN})
        add_judgment(conn, unit, "body", "main_promise", choice(promise))
    other = add_ad(conn, "linkedin:13", brand="Initech Intel", body="credit limits are gone")
    add_element(conn, other, "body", {"text": "credit limits are gone"})
    add_judgment(conn, other, "body", "main_promise", choice("save_money"))
    build_concepts(conn)


def test_search_summary_counts_concepts_by_default(paths, jev):
    _seed(paths, _twins)
    outcome, _ = _search(paths, query="credit limits")
    assert len(outcome.matches) == 3  # the match list still shows every variant
    s = outcome.summary
    assert s.count_mode == "concepts" and s.unit_label == "concepts"
    assert dict(s.by_brand) == {"Globex Leads": 1, "Initech Intel": 1}
    assert s.competitor_matches == 2 and s.judged_competitor_matches == 2
    # The concept is judged through its representative, the earliest-collected copy.
    assert dict(s.distributions["main_promise"]) == {"save_time": 1, "save_money": 1}


def test_search_count_variants(paths, jev):
    _seed(paths, _twins)
    outcome, _ = _search(paths, query="credit limits", count="variants")
    s = outcome.summary
    assert s.count_mode == "variants" and s.unit_label == "ads"
    assert dict(s.by_brand) == {"Globex Leads": 2, "Initech Intel": 1}
    assert dict(s.distributions["main_promise"]) == {"save_time": 1, "grow_revenue": 1, "save_money": 1}
    md = outcome.md_path.read_text(encoding="utf-8")
    assert "| Brand | Ads |" in md


def test_concept_member_stands_in_when_the_representative_did_not_match():
    from adsaudit.search.index import Unit
    from adsaudit.search.report import Match, summarize

    def unit(uid, concept, rep):
        return Unit(uid, uid.split("#")[0], "Globex Leads", "linkedin", False, concept_id=concept, representative=rep)

    a = Match(unit("linkedin:2#v0", "c1", "linkedin:1#v0"), 0.9, "central")
    b = Match(unit("linkedin:3#v0", "c1", "linkedin:1#v0"), 0.8, "central")
    a.angles["main_promise"], b.angles["main_promise"] = "save_time", "grow_revenue"
    s = summarize([a, b], None)
    assert dict(s.by_brand) == {"Globex Leads": 1}
    assert dict(s.distributions["main_promise"]) == {"save_time": 1}  # the best-ranked member


def test_cli_search_count_flag(capsys, paths, jev):
    _seed(paths, _twins)
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits", "--yes")
    assert code == 0, err
    assert "Matches by brand (concepts): Globex Leads 1" in out
    code, out, err = _cli(capsys, "-w", str(paths.root), "search", "credit limits", "--yes", "--count", "variants")
    assert code == 0, err
    assert "Matches by brand (ads): Globex Leads 2" in out
    with pytest.raises(SystemExit):
        _cli(capsys, "-w", str(paths.root), "search", "credit limits", "--count", "brands")
