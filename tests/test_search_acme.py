"""End to end on the fictional Acme demo: init --demo, run normalize/elements/judge, then search.
Jev is mocked at requests.post (pack answers and relevance answers both deterministic)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import requests

from adsaudit import cli
from adsaudit.stages import judge as judge_mod
from tests.search_data import FakeJev, ad_text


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
    if "credit" in text:
        return 0.9, "central"
    if "export" in text:  # a paraphrase: "export" without "credit limits"
        return 0.6, "passing"
    return 0.05, "none"


@pytest.fixture
def jev(monkeypatch):
    fake = FakeJev(_rule)
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)
    return fake


def _cli(capsys, *argv):
    code = cli.main(list(argv))
    out, err = capsys.readouterr()
    return code, out, err


def _db(ws: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(ws / "audit.db")
    conn.row_factory = sqlite3.Row
    return conn


def _units_with(ws: Path, *words: str) -> set[str]:
    with closing(_db(ws)) as conn:
        rows = conn.execute("SELECT unit_id, text FROM ad_text_fts").fetchall()
    return {r["unit_id"] for r in rows if any(w in r["text"].lower() for w in words)}


@pytest.fixture
def ws(capsys, tmp_path, jev):
    code, _, err = _cli(capsys, "init", "demo", "--demo")
    assert code == 0, err
    root = tmp_path / "workspaces" / "demo"
    code, _, err = _cli(capsys, "-w", str(root), "run", "--stages", "normalize,elements,judge", "--yes")
    assert code == 0, err
    return root


def test_search_end_to_end_on_the_acme_demo(capsys, ws, jev):
    judge_calls = len(jev.bodies)
    assert judge_calls > 0 and not jev.search_bodies
    with closing(_db(ws)) as conn:
        corpus = conn.execute("SELECT COUNT(*) FROM ad_text_fts").fetchone()[0]

    code, out, err = _cli(capsys, "-w", str(ws), "search", "credit limits", "--yes")
    assert code == 0, err
    # Small corpus: every current unit goes to Jev, once.
    assert len(jev.search_bodies) == corpus
    assert {b["state"]["topic"] for b in jev.search_bodies} == {"credit limits"}

    credit = _units_with(ws, "credit")
    paraphrase = _units_with(ws, "export") - credit
    assert credit and paraphrase
    with closing(_db(ws)) as conn:
        search = conn.execute("SELECT * FROM searches").fetchone()
        results = conn.execute(
            "SELECT r.*, a.brand FROM search_results r JOIN variants v ON v.variant_id = r.unit_id "
            "JOIN ads a ON a.record_id = v.record_id WHERE r.matched = 1 ORDER BY r.rank"
        ).fetchall()
        run = conn.execute("SELECT * FROM runs WHERE run_id = ?", (search["run_id"],)).fetchone()
        cost = conn.execute("SELECT TOTAL(estimated_usd) FROM costs WHERE run_id = ?", (search["run_id"],)).fetchone()[0]
    assert {r["unit_id"] for r in results} == credit | paraphrase
    assert [r["role"] for r in results[: len(credit)]] == ["central"] * len(credit)  # central ranks first
    assert search["candidates"] == corpus and search["matches"] == len(results)
    assert run["kind"] == "maintenance" and run["status"] == "succeeded"
    assert cost == pytest.approx(search["cost_usd"]) and cost > 0
    competitor = [r for r in results if r["brand"] != "Acme Data"]
    assert competitor, "a competitor ad found through the paraphrase"

    report = Path(next(line for line in out.splitlines() if line.startswith("Report: ")).removeprefix("Report: "))
    md = report.read_text(encoding="utf-8")
    assert "# Ad search: credit limits" in md
    assert "Acme Data \\(you\\)" in md and "Initech Intel" in md
    # The judge stage ran, so competitor matches carry angles (FakeJev picks each first option).
    assert "save_time" in md and "| not judged |" not in md
    assert "every option is used" in md  # FakeJev says yes (0.7) to every promises_present option
    csv_text = report.with_suffix(".csv").read_text(encoding="utf-8-sig")
    assert len(csv_text.strip().splitlines()) == len(results) + 1

    # The same search again: all from the cache, no calls, no cost.
    calls = len(jev.bodies)
    code, out, err = _cli(capsys, "-w", str(ws), "search", "credit limits")
    assert code == 0, err
    assert len(jev.bodies) == calls
    assert "Cost $0.0000 (0 calls" in out


def test_text_index_is_refreshed_after_a_second_normalize(capsys, ws, jev, tmp_path):
    source = json.loads((ws / "raw" / "linkedin_700000011.json").read_text(encoding="utf-8"))
    source["library_id"] = "700009999"
    source["library_url"] = "https://example.invalid/library/linkedin/700009999"
    source["variants"][0]["body"] = "Pooled credits that never run out: zebra-grade coverage."
    (ws / "raw" / "linkedin_700009999.json").write_text(json.dumps(source), encoding="utf-8")

    code, _, err = _cli(capsys, "-w", str(ws), "run", "--stages", "normalize")
    assert code == 0, err
    assert _units_with(ws, "zebra") == {"linkedin:700009999#v0"}
    with closing(_db(ws)) as conn:
        state = conn.execute("SELECT COUNT(*) FROM text_index_state").fetchone()[0]
    assert state == 1

    code, out, err = _cli(capsys, "-w", str(ws), "search", "zebra", "--no-jev")
    assert code == 0, err
    assert "Text index refreshed" not in out  # normalize already rebuilt it
    assert "linkedin" in out and "Globex Leads" in out
    with closing(_db(ws)) as conn:
        units = [r[0] for r in conn.execute("SELECT unit_id FROM search_results WHERE matched = 1")]
    assert units == ["linkedin:700009999#v0"]
