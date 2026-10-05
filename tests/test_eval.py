"""Eval: agreement, Wilson intervals, confusion tables, calibration, repeatability and the report."""

from __future__ import annotations

import json

import pytest

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.judge import client
from adsaudit.judge.client import JevFatalError, JevResult, JevTransientError
from adsaudit.ops.prices import PRICES
from adsaudit.stages import eval as eval_stage
from adsaudit.stages.eval import md_cell, run_eval, wilson
from tests.review_data import (
    RUN,
    WORKSPACE,
    add_ad,
    add_element,
    add_judgment,
    add_review,
    add_run,
    choice_answer,
    noul_answer,
    score_answer,
)

EVAL_RUN = "20261003T120000000000Z-bbbbbb"
LEGEND = {"0": "vague", "1": "some", "2": "specific", "3": "very specific"}


def _ws(**overrides):
    return Workspace.model_validate({**WORKSPACE, **overrides})


def _choice(choice):
    probs = {"stat": 0.1, "question": 0.1, "claim": 0.1, "other": 0.1}
    probs[choice] = 0.7
    return choice_answer(choice, probs)


def _score(score):
    return score_answer(score, {"0": 0.1, "1": 0.2, "2": 0.3, "3": 0.4}, LEGEND)


@pytest.fixture
def conn(tmp_path):
    with database(tmp_path / "audit.db") as c:
        add_run(c)
        add_run(c, EVAL_RUN, kind="eval")
        yield c


@pytest.fixture
def reviewed(conn):
    """Hand-computed fixture. hook_type 2/4, names_pain 2/5, hook_specificity 2/2."""
    v = add_ad(conn, "linkedin:1")
    s = add_element(conn, v, "hook", {"hook_text": "Cut bounce rates by 40%"})
    v2 = add_ad(conn, "linkedin:2")
    s2 = add_element(conn, v2, "hook", {"hook_text": "Still buying stale lists?"})
    v3 = add_ad(conn, "meta:3", platform="meta", brand="Globex Leads")
    s3 = add_element(conn, v3, "hook", {"hook_text": "Data you can trust"})

    def j(unit, state, qid, answer, **kw):
        return add_judgment(conn, unit, "hook", qid, answer, state_sha256=state, **kw)

    # choice: hook_type, one question per unit, so spread over extra units
    units = [(v, s), (v2, s2), (v3, s3)]
    for n in range(3):
        vv = add_ad(conn, f"linkedin:{10 + n}")
        units.append((vv, add_element(conn, vv, "hook", {"hook_text": f"Hook {n}"})))
    add_review(conn, j(*units[0], "hook_type", _choice("stat")), "confirm")
    add_review(conn, j(*units[1], "hook_type", _choice("stat")), "correct", {"choice": "question"})
    add_review(conn, j(*units[2], "hook_type", _choice("question")), "confirm")
    add_review(conn, j(*units[3], "hook_type", _choice("claim")), "correct", {"choice": "stat"})
    add_review(conn, j(*units[4], "hook_type", _choice("stat")), "skip")  # skip only: excluded
    j(*units[5], "hook_type", _choice("stat"))  # unreviewed: excluded
    stale = j(v, "0" * 64, "hook_type", _choice("other"))  # not current: excluded
    add_review(conn, stale, "confirm")

    # noul: names_pain
    add_review(conn, j(*units[0], "names_pain", noul_answer(0.5)), "confirm")  # yes/yes
    add_review(conn, j(*units[1], "names_pain", noul_answer(0.49)), "correct", {"noul": True})  # no/yes
    add_review(conn, j(*units[2], "names_pain", noul_answer(0.9)), "correct", {"noul": False})  # yes/no
    add_review(conn, j(*units[3], "names_pain", noul_answer(0.1)), "confirm")  # no/no
    later = j(*units[4], "names_pain", noul_answer(0.8))
    add_review(conn, later, "confirm", at="2026-10-03T01:00:00+00:00")
    add_review(conn, later, "correct", {"noul": False}, at="2026-10-03T02:00:00+00:00")  # latest wins: yes/no

    # score: hook_specificity (rounded level)
    add_review(conn, j(*units[0], "hook_specificity", _score(2.5)), "correct", {"score": 3})  # 3/3
    add_review(conn, j(*units[1], "hook_specificity", _score(1.49)), "confirm")  # 1/1
    return conn


def _by_q(report):
    return {a.question_id: a for a in report.agreement}


def test_wilson_matches_hand_computed_values():
    lo, hi = wilson(8, 10)
    assert lo == pytest.approx(0.4902, abs=1e-4) and hi == pytest.approx(0.9433, abs=1e-4)
    lo, hi = wilson(2, 4)
    assert lo == pytest.approx(0.1500, abs=1e-4) and hi == pytest.approx(0.8500, abs=1e-4)
    lo, hi = wilson(0, 5)
    assert lo == 0.0 and hi == pytest.approx(0.4345, abs=1e-4)
    lo, hi = wilson(5, 5)
    assert lo == pytest.approx(0.5655, abs=1e-4) and hi == pytest.approx(1.0)
    assert wilson(0, 0) == (None, None)


def test_agreement_per_question(reviewed, tmp_path):
    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path)
    q = _by_q(report)
    assert (q["hook_type"].qtype, q["hook_type"].n, q["hook_type"].agree) == ("choice", 4, 2)
    assert q["hook_type"].pct == pytest.approx(50.0)
    assert q["hook_type"].ci_low == pytest.approx(0.15, abs=1e-4)
    assert q["hook_type"].ci_high == pytest.approx(0.85, abs=1e-4)
    assert (q["names_pain"].qtype, q["names_pain"].n, q["names_pain"].agree) == ("noul", 5, 2)
    assert q["names_pain"].pct == pytest.approx(40.0)
    assert (q["hook_specificity"].qtype, q["hook_specificity"].n, q["hook_specificity"].agree) == ("score", 2, 2)
    assert q["names_pain"].confusion is None and q["hook_specificity"].confusion is None


def test_choice_confusion_table(reviewed, tmp_path):
    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path)
    assert _by_q(report)["hook_type"].confusion == {
        "stat": {"stat": 1, "question": 1},
        "question": {"question": 1},
        "claim": {"stat": 1},
    }


def test_calibration_by_confidence_decile(conn, tmp_path):
    v = add_ad(conn, "linkedin:1")
    s = add_element(conn, v, "hook", {"hook_text": "x"})
    cases = [("a", 0.95, "confirm"), ("b", 0.91, "correct"), ("c", 1.0, "confirm"), ("d", 0.55, "confirm"),
             ("e", 0.3, "correct"), ("f", 0.6, "correct")]
    for qid, conf, decision in cases:
        jid = add_judgment(conn, v, "hook", qid, noul_answer(0.9), state_sha256=s, confidence=conf)
        add_review(conn, jid, decision, {"noul": False} if decision == "correct" else None)
    report = run_eval(conn, _ws(), EVAL_RUN, ws_root=tmp_path)
    buckets = {(b.lo, b.hi): b for b in report.calibration}
    assert set(buckets) == {(0.9, 1.0), (0.5, 0.6), (0.6, 0.7), (0.3, 0.4)}
    top = buckets[(0.9, 1.0)]
    assert (top.n, top.agree) == (3, 2)
    assert top.mean_confidence == pytest.approx((0.95 + 0.91 + 1.0) / 3)
    assert top.pct == pytest.approx(200 / 3)
    assert (buckets[(0.5, 0.6)].n, buckets[(0.5, 0.6)].agree) == (1, 1)
    assert (buckets[(0.6, 0.7)].n, buckets[(0.6, 0.7)].agree) == (1, 0)
    assert [b.lo for b in report.calibration] == sorted(b.lo for b in report.calibration)


def test_report_written_with_tables(reviewed, tmp_path):
    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path)
    path = tmp_path / "reports" / f"eval-{EVAL_RUN}.md"
    assert report.report_path == path
    text = path.read_text(encoding="utf-8")
    assert "| hook_type | choice | 4 | 50.0% | 15.0%–85.0% |" in text
    assert "| names_pain | noul | 5 | 40.0% |" in text
    assert "## Calibration" in text
    assert "## Confusion: hook_type" in text
    assert "Repeatability: not run" in text
    assert report.summary_lines()  # printable summary for the CLI


def test_report_escapes_table_cells(conn, tmp_path):
    v = add_ad(conn, "linkedin:1")
    s = add_element(conn, v, "hook", {"hook_text": "x"})
    evil = "a|b\nc <img src=x>"
    jid = add_judgment(conn, v, "hook", "q|1", choice_answer(evil, {evil: 0.6, "plain": 0.4}), state_sha256=s)
    add_review(conn, jid, "correct", {"choice": "plain"})
    run_eval(conn, _ws(), EVAL_RUN, ws_root=tmp_path)
    text = (tmp_path / "reports" / f"eval-{EVAL_RUN}.md").read_text(encoding="utf-8")
    assert "a\\|b c &lt;img src=x&gt;" in text
    assert "q\\|1" in text
    assert "<img" not in text
    for line in text.splitlines():
        if line.startswith("|"):
            assert line.endswith("|")


def test_md_cell():
    assert md_cell("a|b") == "a\\|b"
    assert md_cell("x\r\ny\nz w") == "x y z w"
    assert md_cell("back\\slash") == "back\\\\slash"
    assert md_cell("<b>&") == "&lt;b&gt;&amp;"
    assert md_cell("‮abc\x1b") == "abc"
    assert md_cell(None) == ""
    assert md_cell(True) == "yes"


def test_bad_run_id_rejected(conn, tmp_path):
    with pytest.raises(UserError):
        run_eval(conn, _ws(), "../escape", ws_root=tmp_path)


def test_ws_root_defaults_to_database_folder(reviewed, tmp_path):
    report = run_eval(reviewed, _ws(), EVAL_RUN)
    assert report.report_path == tmp_path / "reports" / f"eval-{EVAL_RUN}.md"


# --- repeatability -----------------------------------------------------------------------------


def _no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network call in a test")

    monkeypatch.setattr(client.requests, "post", boom)


def _requests_for(row):
    payload = json.loads(row["payload"])
    questions = {
        "hook_type": {"type": "choice", "instructions": "Kind of hook?", "criteria": {"stat": "s", "question": "q", "claim": "c", "other": "o"}},
        "names_pain": {"type": "noul", "instructions": "Names a pain?"},
        "hook_specificity": {"type": "score", "instructions": "How specific?", "criteria": list(LEGEND.values())},
    }
    return [(payload, questions)]


def test_repeat_refuses_without_confirm_and_makes_no_calls(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    calls = []
    with pytest.raises(UserError, match="--yes"):
        run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=3, requests_for=_requests_for,
                 call=lambda *a, **k: calls.append(a))
    assert calls == []
    assert not (tmp_path / "reports").exists()


def test_repeat_needs_request_builder(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    with pytest.raises(UserError, match="question packs"):
        run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=1, confirm=True)


def test_negative_repeat_rejected(reviewed, tmp_path):
    with pytest.raises(UserError):
        run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=-1, confirm=True)


def _fake_call(answers_for, calls):
    def call(state, questions, **kwargs):
        calls.append((state, sorted(questions)))
        return JevResult(answers=answers_for(state, questions), model="jev-1.13.0", input_tokens=500,
                         attempts=1, latency_ms=3, provider="typesafe")
    return call


def _flip_answers(state, questions):
    # Disagree on hook_type (always "other"), agree on names_pain direction, same score level.
    return {
        "hook_type": _choice("other"),
        "names_pain": noul_answer(0.6),
        "hook_specificity": _score(2.6),
    }


def _snapshot(conn):
    return [tuple(r) for r in conn.execute("SELECT * FROM judgments ORDER BY judgment_id")]


def test_repeat_measures_disagreement_records_cost_and_keeps_judgments(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    before = _snapshot(reviewed)
    calls = []
    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=2, confirm=True, seed=5,
                      requests_for=_requests_for, call=_fake_call(_flip_answers, calls))
    assert _snapshot(reviewed) == before  # never overwrites judgments
    assert len(calls) == 2
    assert report.repeat_units == 2
    stats = {r.question_id: r for r in report.repeat}
    assert set(stats) <= {"hook_type", "names_pain", "hook_specificity"}
    ht = stats["hook_type"]
    assert ht.n >= 1 and ht.disagreements == ht.n and ht.rate == pytest.approx(1.0)
    # choice: |0.7-0.1| on two keys, 0 on the other two -> mean 0.3 (when the original wasn't "other")
    assert 0 < ht.mean_abs_diff <= 0.3 + 1e-9
    cost = reviewed.execute(
        "SELECT SUM(estimated_usd), SUM(units), COUNT(*) FROM costs WHERE run_id = ? AND provider = 'jev' AND stage = 'eval'",
        (EVAL_RUN,),
    ).fetchone()
    assert cost[2] == 2 and cost[1] == 1000
    assert cost[0] == pytest.approx(1000 * PRICES["jev_input_token"].usd)
    assert report.repeat_cost_usd == pytest.approx(1000 * PRICES["jev_input_token"].usd)
    assert reviewed.execute("SELECT COUNT(*) FROM costs WHERE unit = 'reserved'").fetchone()[0] == 0
    text = report.report_path.read_text(encoding="utf-8")
    assert "## Repeatability" in text


def test_repeat_noul_and_score_maths(conn, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    v = add_ad(conn, "linkedin:1")
    s = add_element(conn, v, "hook", {"hook_text": "x"})
    add_judgment(conn, v, "hook", "names_pain", noul_answer(0.7), state_sha256=s)
    add_judgment(conn, v, "hook", "hook_specificity", _score(1.4), state_sha256=s)
    add_judgment(conn, v, "hook", "hook_type", _choice("stat"), state_sha256=s)
    answers = {
        "names_pain": noul_answer(0.4),  # flips side, |diff| 0.3
        "hook_specificity": score_answer(1.45, {"0": 0.1, "1": 0.2, "2": 0.3, "3": 0.4}, LEGEND),  # same level
        "hook_type": _choice("stat"),
    }
    report = run_eval(conn, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=1, confirm=True,
                      requests_for=_requests_for, call=_fake_call(lambda st, q: answers, []))
    stats = {r.question_id: r for r in report.repeat}
    assert (stats["names_pain"].n, stats["names_pain"].disagreements) == (1, 1)
    assert stats["names_pain"].mean_abs_diff == pytest.approx(0.3)
    assert (stats["hook_specificity"].disagreements, stats["hook_specificity"].mean_abs_diff) == (0, 0)
    assert (stats["hook_type"].disagreements, stats["hook_type"].mean_abs_diff) == (0, 0)


def test_repeat_bypasses_the_cache_through_the_real_client(conn, tmp_path, monkeypatch):
    """Default call path: call_jev with requests.post mocked. Two evals = two posts (no cache)."""
    v = add_ad(conn, "linkedin:1")
    s = add_element(conn, v, "hook", {"hook_text": "x"})
    add_judgment(conn, v, "hook", "names_pain", noul_answer(0.7), state_sha256=s)
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-key-not-real")
    posts = []

    class Resp:
        status_code = 200
        headers: dict = {}
        text = ""

        def json(self):
            return {"model": "jev-1.13.0", "usage": {"input_tokens": 40},
                    "answers": {"names_pain": {"type": "noul", "noul": 0.7}}}

    monkeypatch.setattr(client.requests, "post", lambda *a, **k: posts.append(k) or Resp())

    def only_noul(row):
        return [(json.loads(row["payload"]), {"names_pain": {"type": "noul", "instructions": "Names a pain?"}})]

    for _ in range(2):
        run_eval(conn, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=1, confirm=True, requests_for=only_noul)
    assert len(posts) == 2
    assert not (tmp_path / "cache").exists()


def test_repeat_stops_at_the_spend_cap(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    calls = []
    ws = _ws(budgets={"per_run_usd": {"jev": 0.0}})
    report = run_eval(reviewed, ws, EVAL_RUN, ws_root=tmp_path, repeat=3, confirm=True,
                      requests_for=_requests_for, call=_fake_call(_flip_answers, calls))
    assert calls == []
    assert report.repeat_stopped and "cap" in report.repeat_stopped
    assert reviewed.execute("SELECT COUNT(*) FROM costs").fetchone()[0] == 0


def test_repeat_transient_error_skips_and_fatal_halts(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    n = {"calls": 0}

    def flaky(state, questions, **kwargs):
        n["calls"] += 1
        if n["calls"] == 1:
            raise JevTransientError("Gave up after 4 attempts")
        return _fake_call(_flip_answers, [])(state, questions)

    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=2, confirm=True, seed=1,
                      requests_for=_requests_for, call=flaky)
    assert n["calls"] == 2
    assert report.repeat_units == 1
    skipped = reviewed.execute("SELECT outcome, stage FROM failures WHERE run_id = ?", (EVAL_RUN,)).fetchall()
    assert [tuple(r) for r in skipped] == [("skipped", "eval")]
    assert reviewed.execute("SELECT COUNT(*) FROM costs WHERE unit = 'reserved'").fetchone()[0] == 0

    def fatal(state, questions, **kwargs):
        raise JevFatalError("HTTP 401: bad key")

    with pytest.raises(UserError, match="401"):
        run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=1, confirm=True,
                 requests_for=_requests_for, call=fatal)
    outcomes = [r[0] for r in reviewed.execute("SELECT outcome FROM failures WHERE run_id = ?", (EVAL_RUN,))]
    assert "halted" in outcomes
    assert reviewed.execute("SELECT COUNT(*) FROM costs WHERE unit = 'reserved'").fetchone()[0] == 0


def test_eval_with_no_reviews_still_writes_a_report(conn, tmp_path):
    report = run_eval(conn, _ws(), EVAL_RUN, ws_root=tmp_path)
    assert report.agreement == [] and report.calibration == []
    assert "No reviewed judgments yet" in report.report_path.read_text(encoding="utf-8")


def test_module_exports():
    assert eval_stage.EvalReport is not None
    assert RUN != EVAL_RUN


# --- security review follow-ups ------------------------------------------------------------------


def test_repeat_pins_the_workspace_judge_provider(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    seen = []

    def call(state, questions, **kwargs):
        seen.append(kwargs.get("provider"))
        return _fake_call(_flip_answers, [])(state, questions)

    run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=1, confirm=True,
             requests_for=_requests_for, call=call)
    assert seen == ["typesafe"]
    providers = {r[0] for r in reviewed.execute("SELECT provider FROM costs WHERE run_id = ?", (EVAL_RUN,))}
    assert providers == {"jev"}


def test_repeat_needs_a_judge_provider(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)
    calls = []
    with pytest.raises(UserError):
        run_eval(reviewed, _ws(providers={}), EVAL_RUN, ws_root=tmp_path, repeat=1, confirm=True,
                 requests_for=_requests_for, call=_fake_call(_flip_answers, calls))
    assert calls == []


def test_repeat_skips_and_counts_model_mismatches(reviewed, tmp_path, monkeypatch):
    _no_network(monkeypatch)

    def other_model(state, questions, **kwargs):
        return JevResult(answers=_flip_answers(state, questions), model="jev-1.13.1", input_tokens=500,
                         attempts=1, latency_ms=3, provider="typesafe")

    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path, repeat=2, confirm=True, seed=5,
                      requests_for=_requests_for, call=other_model)
    assert report.repeat == []
    assert report.repeat_model_mismatches > 0
    assert "model mismatch" in report.report_path.read_text(encoding="utf-8")


def test_score_calibration_uses_probability_of_the_rounded_level(conn, tmp_path):
    v = add_ad(conn, "linkedin:1")
    s = add_element(conn, v, "hook", {"hook_text": "x"})
    answer = score_answer(1.0, {"0": 0.45, "1": 0.1, "2": 0.45}, {"0": "a", "1": "b", "2": "c"})
    answer["confidence"] = 0.45
    jid = add_judgment(conn, v, "hook", "hook_specificity", answer, state_sha256=s, confidence=0.45)
    add_review(conn, jid, "confirm")
    report = run_eval(conn, _ws(), EVAL_RUN, ws_root=tmp_path)
    [bucket] = report.calibration
    assert (bucket.lo, bucket.hi) == (0.1, 0.2)
    assert bucket.mean_confidence == pytest.approx(0.1)


def test_report_counts_reviews_superseded_by_newer_judgments(reviewed, tmp_path):
    report = run_eval(reviewed, _ws(), EVAL_RUN, ws_root=tmp_path)
    assert report.superseded_reviews == 1  # the stale hook_type judgment
    assert "1 reviewed judgments were excluded because a newer judgment superseded them" in (
        report.report_path.read_text(encoding="utf-8")
    )
