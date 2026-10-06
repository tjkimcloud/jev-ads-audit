import hashlib
import json
import math
import shutil
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
import yaml

from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Budgets
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.judge import client
from adsaudit.ops.manifest import start_run
from adsaudit.ops.prices import PRICES
from adsaudit.packs import PACKS_DIR, build_requests, load_packs
from adsaudit.stages import judge as judge_mod
from adsaudit.stages.judge import TOKEN_FIT, TokenBucket, estimate_tokens, judge, reservation_tokens

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"
POST = "adsaudit.judge.client.requests.post"
PRICE = PRICES["jev_input_token"].usd
NOTE = yaml.safe_load((PACKS_DIR / "core.yaml").read_text())["injection_note"]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("test tried to reach the network; patch requests.post")

    monkeypatch.setattr(requests.sessions.Session, "request", refuse)


@pytest.fixture(autouse=True)
def _fake_key_and_no_backoff(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("TYPESAFE_API_KEY", "test-fake-key-not-real")
    # Retries back off with real sleeps; skip them (the backoff wait still honours the stop flag).
    monkeypatch.setattr(judge_mod, "BACKOFF_SCALE", 0.0)


# --- helpers ----------------------------------------------------------------------------------


def _sha(payload) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _payloads(i: int) -> dict:
    hook = f"Half your emails bounce. Acme Data fixes that in {i + 2} days."
    body = f"Stop paying per record. Acme Data verifies every contact every 90 days. Variant {i}."
    return {
        "hook": {"text": hook},
        "body": {"text": body},
        "offer": {"cta": "Book a demo", "headline": f"See verified data live, demo {i}"},
        "whole": {"hook": {"text": hook}, "body": {"text": body}, "offer": {"cta": "Book a demo"}},
        "subject": {
            "ad": {"text": body},
            "subject": {"name": "Acme Data", "positioning": "Verified contact data without per-record credit limits."},
        },
    }


SKIPPED = {"visual": "no_vision_description", "page": "no_landing_page_fetched", "match": "no_landing_page_fetched"}


SEEN_AT = "2026-10-01T00:00:00+00:00"


def _add_unit(conn, i: int, *, candidates=None, payloads=None) -> str:
    """One creative unit whose variant is current (same observation as its ad), plus its elements."""
    record_id = f"linkedin:9000{i:03d}"
    unit_id = f"{record_id}#v0"
    run = conn.execute("SELECT run_id FROM runs ORDER BY run_id LIMIT 1").fetchone()[0]
    conn.execute(
        "INSERT OR IGNORE INTO advertisers (brand, platform, platform_id, kind, verified) "
        "VALUES ('Globex Leads', 'linkedin', 'globex-leads', 'page', 1)"
    )
    conn.execute(
        "INSERT INTO ads (record_id, platform, brand, advertiser_platform_id, format, is_subject_brand, "
        "last_observed_run, last_collected_at) VALUES (?, 'linkedin', 'Globex Leads', 'globex-leads', 'image', 0, ?, ?)",
        (record_id, run, SEEN_AT),
    )
    conn.execute(
        "INSERT INTO variants (variant_id, record_id, version_index, last_observed_run, last_collected_at) "
        "VALUES (?, ?, 0, ?, ?)",
        (unit_id, record_id, run, SEEN_AT),
    )
    for element, payload in (payloads or _payloads(i)).items():
        cand = candidates if element == "hook" else None
        _put_element(conn, unit_id, element, payload, cand)
    for element, reason in SKIPPED.items():
        conn.execute(
            "INSERT INTO elements (unit_id, element, record_id, variant_id, payload, extraction_method, skipped_reason) "
            "VALUES (?, ?, ?, ?, NULL, 'code', ?)",
            (unit_id, element, record_id, unit_id, reason),
        )
    return unit_id


def _put_element(conn, unit_id, element, payload, candidates=None):
    record_id = unit_id.split("#")[0]
    conn.execute(
        "INSERT INTO elements (unit_id, element, record_id, variant_id, payload, extraction_method, candidates, payload_sha256) "
        "VALUES (?, ?, ?, ?, ?, 'code', ?, ?) ON CONFLICT (unit_id, element) DO UPDATE SET "
        "payload = excluded.payload, candidates = excluded.candidates, payload_sha256 = excluded.payload_sha256",
        (unit_id, element, record_id, unit_id, json.dumps(payload), json.dumps(candidates) if candidates else None, _sha(payload)),
    )


class FakeJev:
    """Stands in for the Jev API behind requests.post. Thread-safe."""

    def __init__(self, latency=0.0, tokens=None, fail=None):
        self.latency = latency
        self.tokens = tokens  # None: tokens = the reservation for the body (so commits equal reservations)
        self.fail = fail  # callable(body) -> response or None
        self.bodies = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0

    def answer(self, qid, q):
        if q["type"] == "choice":
            keys = list(q["criteria"])
            choice = "c1" if qid == "hook_candidate" else keys[0]
            probs = {k: (0.9 if k == choice else 0.1 / (len(keys) - 1)) for k in keys}
            return {"type": "choice", "choice": choice, "confidence": 0.9, "probabilities": probs}
        if q["type"] == "noul":
            return {"type": "noul", "noul": 0.8}
        n = len(q["criteria"])
        probs = {str(i): 1 / n for i in range(n)}
        return {"type": "score", "score": 1.5, "confidence": 0.7, "legend": {str(i): t for i, t in enumerate(q["criteria"])}, "probabilities": probs}

    def __call__(self, endpoint, headers=None, data=None, timeout=None):
        body = json.loads(data)
        with self.lock:
            self.bodies.append(body)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.latency:
                time.sleep(self.latency)
            if self.fail and (resp := self.fail(body)) is not None:
                return resp
            tokens = self.tokens if self.tokens is not None else reservation_tokens(body["state"], body["questions"])
            answers = {qid: self.answer(qid, q) for qid, q in body["questions"].items()}
            return _resp(200, {"model": "jev-1.13.0", "answers": answers, "usage": {"input_tokens": tokens}})
        finally:
            with self.lock:
                self.active -= 1


def _resp(status, body):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    r.text = json.dumps(body)
    r.headers = {}
    return r


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {"stages": ["judge"]})
        yield ws, root, conn, run_id


@pytest.fixture(scope="module")
def resolved():
    return load_packs(["core", "b2b-data"])


def _judge(env, resolved, **kw):
    ws, root, conn, run_id = env
    kw.setdefault("mode", "pilot")
    return judge(conn, kw.pop("ws", ws), kw.pop("run_id", run_id), ws_root=root, resolved=resolved, **kw)


def _expected_questions(conn, resolved) -> int:
    rows = conn.execute("SELECT * FROM elements WHERE skipped_reason IS NULL").fetchall()
    return sum(len(r.questions) for row in rows for r in build_requests(row, resolved))


def _count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


# --- tests --------------------------------------------------------------------------------


def test_judges_every_pending_element(env, resolved):
    ws, root, conn, run_id = env
    for i in range(2):
        _add_unit(conn, i)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    expected = _expected_questions(conn, resolved)
    assert report.judgments == expected == _count(conn, "SELECT COUNT(*) FROM judgments")
    assert report.calls == len(fake.bodies) == 10 and report.cache_hits == 0
    assert report.elements_skipped == 6 and report.failed == 0 and report.stopped is None
    rows = conn.execute("SELECT j.*, e.payload_sha256 FROM judgments j JOIN elements e USING (unit_id, element)").fetchall()
    for r in rows:
        assert r["state_sha256"] == r["payload_sha256"]
        assert r["model"] == "jev-1.13.0" and r["pack_version"] == resolved.pack_version
        assert r["run_id"] == run_id and r["cache_hit"] == 0 and r["routed_to"] == "none"
        assert r["pack"] in ("core", "b2b-data")
    choice = conn.execute("SELECT * FROM judgments WHERE question_id = 'primary_pain' LIMIT 1").fetchone()
    assert json.loads(choice["answer"]) == {"type": "choice", "choice": "data_accuracy", "confidence": 0.9}
    assert len(json.loads(choice["probabilities"])) == 10 and choice["confidence"] == 0.9
    noul = conn.execute("SELECT * FROM judgments WHERE question_id = 'names_pain' LIMIT 1").fetchone()
    assert json.loads(noul["answer"])["noul"] == 0.8
    assert json.loads(noul["probabilities"]) == pytest.approx({"yes": 0.8, "no": 0.2})
    assert noul["confidence"] == pytest.approx(0.8)
    score = conn.execute("SELECT * FROM judgments WHERE question_id = 'hook_specificity' LIMIT 1").fetchone()
    assert json.loads(score["answer"]) == {"type": "score", "score": 1.5, "confidence": 0.7}  # no legend
    assert set(json.loads(score["probabilities"])) == {"0", "1", "2", "3"}


def test_cost_is_split_across_questions_and_matches_the_ledger(env, resolved):
    ws, root, conn, run_id = env
    _add_unit(conn, 0)
    fake = FakeJev(tokens=1000)
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    per_request = 1000 * PRICE
    hook = conn.execute("SELECT cost_usd, input_tokens FROM judgments WHERE element = 'hook'").fetchall()
    assert all(r["cost_usd"] == pytest.approx(per_request / len(hook)) for r in hook)
    assert all(r["input_tokens"] == 1000 for r in hook)
    ledger = conn.execute("SELECT * FROM costs WHERE run_id = ?", (run_id,)).fetchall()
    assert len(ledger) == 5 and {r["unit"] for r in ledger} == {"input_token"}
    assert {r["provider"] for r in ledger} == {"jev"} and {r["stage"] for r in ledger} == {"judge"}
    total = sum(r["estimated_usd"] for r in ledger)
    assert total == pytest.approx(5 * per_request) == pytest.approx(report.cost_usd)
    assert _count(conn, "SELECT SUM(cost_usd) FROM judgments") == pytest.approx(total)


def test_each_request_state_is_only_its_element_payload(env, resolved):
    ws, root, conn, run_id = env
    _add_unit(conn, 0)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        _judge(env, resolved)
    sent = {}
    for body in fake.bodies:
        element = next(e for e, qs in resolved.elements.items() if set(body["questions"]) <= set(qs))
        sent[element] = body["state"]
    assert sent == _payloads(0)


def test_sent_instructions_include_the_injection_note(env, resolved):
    _add_unit(env[2], 0)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        _judge(env, resolved)
    for body in fake.bodies:
        for q in body["questions"].values():
            assert q["instructions"].endswith(NOTE)


def test_two_step_hook_flow(env, resolved):
    ws, root, conn, run_id = env
    candidates = {"c0": "Your list is lying to you.", "c1": "Half your emails bounce.", "c2": "Fix it today."}
    unit = _add_unit(conn, 0, candidates=candidates)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    hook_bodies = [b for b in fake.bodies if "hook_candidate" in b["questions"] or "hook_type" in b["questions"]]
    assert len(hook_bodies) == 2
    first, second = hook_bodies
    assert list(first["questions"]) == ["hook_candidate"] and first["state"] == {"candidates": candidates}
    assert second["state"] == {"text": "Half your emails bounce."}  # c1, the fake's pick
    sha = _sha(_payloads(0)["hook"])
    rows = conn.execute("SELECT question_id, answer, state_sha256 FROM judgments WHERE unit_id = ? AND element = 'hook'", (unit,)).fetchall()
    assert {r["state_sha256"] for r in rows} == {sha}
    picked = next(r for r in rows if r["question_id"] == "hook_candidate")
    assert json.loads(picked["answer"])["choice"] == "c1"
    assert len(rows) == 1 + 5 and report.calls == 6


def test_rerun_with_nothing_pending_makes_no_calls(env, resolved):
    _add_unit(env[2], 0)
    with patch(POST, side_effect=FakeJev()):
        _judge(env, resolved)
    with patch(POST) as post:
        report = _judge(env, resolved)
    post.assert_not_called()
    assert report.requests == 0 and report.judgments == 0


def test_cached_rerun_records_zero_cost(env, resolved):
    ws, root, conn, run_id = env
    candidates = {"c0": "Your list is lying to you.", "c1": "Half your emails bounce."}
    _add_unit(conn, 0, candidates=candidates)
    with patch(POST, side_effect=FakeJev()):
        first = _judge(env, resolved)
    conn.execute("DELETE FROM judgments")
    run2 = start_run(conn, ws.name, "competitor", {"stages": ["judge"]})
    with patch(POST) as post:
        report = _judge(env, resolved, run_id=run2)
    post.assert_not_called()
    assert report.cache_hits == first.calls == 6 and report.calls == 0 and report.cost_usd == 0
    assert report.judgments == first.judgments
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE run_id = ?", run2) == 0  # reservations released
    assert _count(conn, "SELECT COUNT(*) FROM judgments WHERE cache_hit = 1 AND cost_usd = 0 AND latency_ms = 0") == report.judgments


def test_changed_payload_gets_new_judgments_and_keeps_history(env, resolved):
    ws, root, conn, run_id = env
    unit = _add_unit(conn, 0)
    with patch(POST, side_effect=FakeJev()):
        _judge(env, resolved)
    before = _count(conn, "SELECT COUNT(*) FROM judgments")
    new_offer = {"cta": "Start free trial", "headline": "Try it free"}
    _put_element(conn, unit, "offer", new_offer)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    assert len(fake.bodies) == 1 and fake.bodies[0]["state"] == new_offer
    assert _count(conn, "SELECT COUNT(*) FROM judgments") == before + 3 == before + report.judgments
    current = conn.execute(
        "SELECT COUNT(*) FROM judgments j JOIN elements e USING (unit_id, element) "
        "WHERE e.element = 'offer' AND j.state_sha256 = e.payload_sha256"
    ).fetchone()[0]
    assert current == 3


def test_changed_pack_version_rejudges(env, resolved, tmp_path):
    _add_unit(env[2], 0)
    with patch(POST, side_effect=FakeJev()):
        _judge(env, resolved)
    packs = tmp_path / "packs2"
    shutil.copytree(PACKS_DIR, packs)
    path = packs / "core.yaml"
    data = yaml.safe_load(path.read_text())
    data["elements"]["offer"]["questions"]["offer_is_free"]["instructions"] = "Is the offer free? Yes for a free trial; no for a paid plan."
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    changed = load_packs(["core", "b2b-data"], packs_dir=packs)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, changed)
    # Every element is pending under the new version; only the changed request misses the cache.
    assert report.calls == 1 and report.cache_hits == 4
    assert _count(env[2], "SELECT COUNT(DISTINCT pack_version) FROM judgments") == 2


def test_fatal_error_stops_writes_halted_failure_and_fails_the_run(env, resolved):
    ws, root, conn, run_id = env
    for i in range(3):
        _add_unit(conn, i)
    fake = FakeJev(fail=lambda body: _resp(401, {"detail": "bad key"}))
    with patch(POST, side_effect=fake), pytest.raises(UserError, match="401"):
        _judge(env, resolved, concurrency=1)
    assert len(fake.bodies) == 1
    failures = conn.execute("SELECT * FROM failures WHERE run_id = ?", (run_id,)).fetchall()
    assert [f["outcome"] for f in failures] == ["halted"] and failures[0]["stage"] == "judge"
    assert conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0] == "failed"
    assert _count(conn, "SELECT COUNT(*) FROM costs") == 0  # every reservation released
    assert _count(conn, "SELECT COUNT(*) FROM judgments") == 0


def test_fatal_error_with_concurrency_releases_every_reservation(env, resolved):
    ws, root, conn, run_id = env
    for i in range(6):
        _add_unit(conn, i)
    calls = []

    def fail_on_third(body):
        calls.append(1)
        return _resp(403, {"detail": "forbidden"}) if len(calls) == 3 else None

    fake = FakeJev(latency=0.01, fail=fail_on_third)
    with patch(POST, side_effect=fake), pytest.raises(UserError):
        _judge(env, resolved, concurrency=4)
    assert len(fake.bodies) < 30  # stopped early
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0
    # Calls that finished alongside the fatal one were paid for: their judgments and costs are kept.
    paid = _count(conn, "SELECT COUNT(*) FROM costs")
    assert paid == _count(conn, "SELECT COUNT(DISTINCT unit_id || element) FROM judgments")


def test_transient_error_skips_the_item_and_the_rest_continue(env, resolved):
    ws, root, conn, run_id = env
    for i in range(2):
        _add_unit(conn, i)
    broken = _payloads(1)["offer"]
    fake = FakeJev(fail=lambda body: _resp(503, {"detail": "busy"}) if body["state"] == broken else None)
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    assert report.failed == 1 and report.stopped is None
    failures = conn.execute("SELECT * FROM failures WHERE run_id = ?", (run_id,)).fetchall()
    assert len(failures) == 1 and failures[0]["outcome"] == "skipped"
    assert failures[0]["record"] == "linkedin:9000001#v0/offer" and failures[0]["attempts"] == 4
    assert broken["headline"] not in failures[0]["error"]
    assert _count(conn, "SELECT COUNT(DISTINCT unit_id || element) FROM judgments") == 9
    assert conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0] == "running"
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0
    # The skipped element is still pending next time.
    fake.fail = None
    with patch(POST, side_effect=fake):
        again = _judge(env, resolved)
    assert again.calls == 1 and again.judgments == 3


def test_malformed_element_row_is_skipped_and_recorded(env, resolved):
    ws, root, conn, run_id = env
    unit = _add_unit(conn, 0)
    conn.execute("UPDATE elements SET payload = 'not json' WHERE unit_id = ? AND element = 'body'", (unit,))
    with patch(POST, side_effect=FakeJev()):
        report = _judge(env, resolved)
    assert report.failed == 1 and report.calls == 4
    f = conn.execute("SELECT * FROM failures").fetchone()
    assert f["outcome"] == "skipped" and f["record"] == f"{unit}/body"


def test_elements_without_a_payload_hash_are_skipped(env, resolved):
    ws, root, conn, run_id = env
    unit = _add_unit(conn, 0)
    conn.execute("UPDATE elements SET payload_sha256 = NULL WHERE unit_id = ? AND element = 'body'", (unit,))
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    assert report.calls == 4 and report.failed == 0 and report.elements_skipped == 4
    assert _count(conn, "SELECT COUNT(*) FROM judgments WHERE element = 'body'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM failures") == 0


def test_facts_select_questions_but_are_never_sent(env, resolved):
    ws, root, conn, run_id = env
    unit = _add_unit(conn, 0)
    visual = {"description": "A founder talking to camera."}
    conn.execute(
        "UPDATE elements SET payload = ?, payload_sha256 = ?, skipped_reason = NULL, facts = ? "
        "WHERE unit_id = ? AND element = 'visual'",
        (json.dumps(visual), _sha(visual), json.dumps({"is_video": True}), unit),
    )
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        _judge(env, resolved)
    sent = next(b for b in fake.bodies if "visual_type" in b["questions"])
    assert sent["state"] == visual and "video_style" in sent["questions"]


def test_only_current_variants_are_judged(env, resolved):
    ws, root, conn, run_id = env
    current = _add_unit(conn, 0)
    old = _add_unit(conn, 1)
    # A newer observation of the ad no longer shows variant v0: it stops being current.
    conn.execute("UPDATE ads SET last_collected_at = '2026-10-02T00:00:00+00:00' WHERE record_id = ?", (old.split("#")[0],))
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved)
    assert report.units == 1 and report.calls == 5
    assert {r[0] for r in conn.execute("SELECT DISTINCT unit_id FROM judgments")} == {current}


def _cached_setup(env, resolved, n):
    ws, root, conn, run_id = env
    for i in range(n):
        _add_unit(conn, i)
    with patch(POST, side_effect=FakeJev()):
        _judge(env, resolved, concurrency=8)
    conn.execute("DELETE FROM judgments")
    return start_run(conn, ws.name, "competitor", {"stages": ["judge"]})


def test_cached_requests_skip_the_pool_the_limiter_and_the_guard(env, resolved, monkeypatch):
    monkeypatch.setattr(judge_mod, "RATE_PER_SECOND", 10_000)  # fast setup; the rerun must not need it
    run2 = _cached_setup(env, resolved, 40)  # 200 requests
    monkeypatch.setattr(judge_mod, "RATE_PER_SECOND", 1)  # one call per second: a cache hit must never wait
    reserved = []
    real_reserve = judge_mod.SpendGuard.reserve
    monkeypatch.setattr(judge_mod.SpendGuard, "reserve", lambda self, *a, **k: reserved.append(a) or real_reserve(self, *a, **k))
    started = time.monotonic()
    with patch(POST) as post:
        report = _judge(env, resolved, run_id=run2)
    elapsed = time.monotonic() - started
    post.assert_not_called()
    assert report.cache_hits == 200 and report.calls == 0 and reserved == []
    assert elapsed < 1.0, elapsed
    assert _count(env[2], "SELECT COUNT(*) FROM costs WHERE run_id = ?", run2) == 0


def test_zero_jev_cap_does_not_block_a_fully_cached_rerun(env, resolved):
    ws = env[0]
    run2 = _cached_setup(env, resolved, 2)
    with patch(POST) as post:
        report = _judge(env, resolved, run_id=run2, ws=_with_cap(ws, 0.0))
    post.assert_not_called()
    assert report.stopped is None and report.cache_hits == 10 and report.judgments > 0


def test_fatal_error_cuts_short_retries_in_progress(env, resolved, monkeypatch):
    monkeypatch.setattr(judge_mod, "BACKOFF_SCALE", 1.0)  # real backoff: 1 + 2 + 4 s if not cut short
    ws, root, conn, run_id = env
    for i in range(2):
        _add_unit(conn, i)
    calls = []

    def fail(body):
        calls.append(1)
        if body["state"] == _payloads(0)["offer"]:
            return _resp(401, {"detail": "bad key"})
        return _resp(503, {"detail": "busy"})  # everything else retries with backoff

    fake = FakeJev(latency=0.05, fail=fail)
    started = time.monotonic()
    with patch(POST, side_effect=fake), pytest.raises(UserError, match="401"):
        _judge(env, resolved, concurrency=4)
    assert time.monotonic() - started < 2.0
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0


def test_a_failure_while_storing_settles_the_reservation(env, resolved, monkeypatch):
    ws, root, conn, run_id = env
    _add_unit(conn, 0)
    real = judge_mod._parse_answer

    def boom(qtype, answer):
        if answer.get("choice") == "data_accuracy":
            raise RuntimeError("storage bug")
        return real(qtype, answer)

    monkeypatch.setattr(judge_mod, "_parse_answer", boom)
    with patch(POST, side_effect=FakeJev()), pytest.raises(RuntimeError, match="storage bug"):
        _judge(env, resolved, concurrency=1)
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0
    # The failed request was a paid call: its cost is kept, not released.
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'input_token'") >= 1


def test_interrupt_commits_completed_paid_calls(env, resolved, monkeypatch):
    ws, root, conn, run_id = env
    for i in range(3):
        _add_unit(conn, i)
    real_wait = judge_mod.wait
    state = {"n": 0}

    def interrupting_wait(fs, *a, **k):
        state["n"] += 1
        if state["n"] == 1:
            real_wait(fs)  # let the first batch finish, then the user presses Ctrl-C
            raise KeyboardInterrupt
        return real_wait(fs, *a, **k)

    monkeypatch.setattr(judge_mod, "wait", interrupting_wait)
    fake = FakeJev(latency=0.01)
    with patch(POST, side_effect=fake), pytest.raises(KeyboardInterrupt):
        _judge(env, resolved, concurrency=4)
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'input_token'") == len(fake.bodies) > 0


def test_invalid_cached_hook_choice_is_asked_again(env, resolved):
    ws, root, conn, run_id = env
    candidates = {"c0": "Your list is lying to you.", "c1": "Half your emails bounce."}
    unit = _add_unit(conn, 0, candidates=candidates)

    class BadChoice(FakeJev):
        def answer(self, qid, q):
            a = super().answer(qid, q)
            if qid == "hook_candidate":
                a["choice"] = "c3"  # not one of this row's candidates
            return a

    bad = BadChoice()
    with patch(POST, side_effect=bad):
        first = _judge(env, resolved)
    # A fresh invalid answer: paid for, recorded, nothing stored for the hook.
    assert first.failed == 1
    assert _count(conn, "SELECT COUNT(*) FROM judgments WHERE element = 'hook'") == 0
    f = conn.execute("SELECT * FROM failures").fetchone()
    assert f["outcome"] == "skipped" and f["record"] == f"{unit}/hook"
    # The cache now holds that invalid answer. The next run asks Jev again instead of trusting it.
    good = FakeJev()
    with patch(POST, side_effect=good):
        second = _judge(env, resolved)
    assert [list(b["questions"]) for b in good.bodies][0] == ["hook_candidate"]
    assert len(good.bodies) == 2 and second.failed == 0
    picked = conn.execute("SELECT answer FROM judgments WHERE question_id = 'hook_candidate'").fetchone()
    assert json.loads(picked[0])["choice"] == "c1"


def test_concurrency_has_no_duplicate_judgments(env, resolved):
    ws, root, conn, run_id = env
    for i in range(16):
        _add_unit(conn, i, candidates={"c0": f"First line {i}.", "c1": f"Second line {i}."} if i % 2 else None)
    fake = FakeJev(latency=0.1)  # longer than the 1/35 s rate spacing, so calls overlap
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved, concurrency=8)
    expected = _expected_questions(conn, resolved)
    assert report.judgments == expected == _count(conn, "SELECT COUNT(*) FROM judgments")
    distinct = _count(conn, "SELECT COUNT(*) FROM (SELECT DISTINCT unit_id, element, question_id FROM judgments)")
    assert distinct == expected
    assert len(fake.bodies) == 16 * 5 + 8  # each request sent once; 8 hooks have a choice step
    assert 1 < fake.max_active <= 8


def _with_cap(ws, usd):
    return ws.model_copy(update={"budgets": Budgets(per_run_usd={**ws.budgets.per_run_usd, "jev": usd})})


def test_spend_cap_stops_the_stage(env, resolved):
    ws, root, conn, run_id = env
    for i in range(4):
        _add_unit(conn, i)
    # Room for about a third of the requests (tokens == the reservation estimate in FakeJev).
    rows = conn.execute("SELECT * FROM elements WHERE skipped_reason IS NULL").fetchall()
    est = [reservation_tokens(r.state, r.jev_questions()) * PRICE for row in rows for r in build_requests(row, resolved)]
    cap = sum(est) / 3
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved, ws=_with_cap(ws, cap), concurrency=1)
    assert report.stopped == "budget" and "jev" in report.message
    assert 0 < report.calls < len(est)
    spent = _count(conn, "SELECT SUM(estimated_usd) FROM costs WHERE run_id = ?", run_id)
    assert spent <= cap + 1e-12
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0
    f = conn.execute("SELECT * FROM failures WHERE run_id = ?", (run_id,)).fetchall()
    assert [r["outcome"] for r in f] == ["halted"]
    # The failure names the request that didn't fit, which is still pending.
    unit_id, element = f[0]["record"].split("/")
    assert _count(conn, "SELECT COUNT(*) FROM judgments WHERE unit_id = ? AND element = ?", unit_id, element) == 0
    assert _count(conn, "SELECT COUNT(*) FROM elements WHERE unit_id = ? AND element = ?", unit_id, element) == 1
    assert conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0] == "running"


def test_concurrent_workers_never_exceed_the_jev_cap(env, resolved):
    ws, root, conn, run_id = env
    for i in range(10):
        _add_unit(conn, i)
    rows = conn.execute("SELECT * FROM elements WHERE skipped_reason IS NULL").fetchall()
    est = [reservation_tokens(r.state, r.jev_questions()) * PRICE for row in rows for r in build_requests(row, resolved)]
    cap = sum(est) / 3  # about a third of the work fits
    capped = _with_cap(ws, cap)
    fake = FakeJev(latency=0.01)  # tokens == reservation, so only the reservations keep spend under the cap
    errors = []

    def worker():
        try:
            with database(root / "audit.db") as own:
                judge(own, capped, run_id, ws_root=root, mode="pilot", resolved=resolved, concurrency=8)
        except Exception as exc:  # surfaced below
            errors.append(exc)

    with patch(POST, side_effect=fake):
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []
    spent = _count(conn, "SELECT SUM(estimated_usd) FROM costs WHERE run_id = ?", run_id)
    assert 0 < spent <= cap + 1e-12
    assert fake.max_active > 1
    assert _count(conn, "SELECT COUNT(*) FROM costs WHERE unit = 'reserved'") == 0


def test_dry_run_makes_no_calls_and_writes_nothing(env, resolved):
    ws, root, conn, run_id = env
    _add_unit(conn, 0, candidates={"c0": "First line.", "c1": "Second line."})
    _add_unit(conn, 1)
    with patch(POST) as post:
        report = _judge(env, resolved, dry_run=True)
    post.assert_not_called()
    assert report.dry_run and report.requests == 11 and report.units == 2
    assert report.est_input_tokens > 0
    assert report.est_usd == pytest.approx(report.est_input_tokens * PRICE)
    for table in ("judgments", "costs", "failures"):
        assert _count(conn, f"SELECT COUNT(*) FROM {table}") == 0
    assert report.token_fit == TOKEN_FIT.describe()
    assert "11 requests" in report.summary() and TOKEN_FIT.describe() in report.summary()


def test_limit_counts_units(env, resolved):
    for i in range(3):
        _add_unit(env[2], i)
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = _judge(env, resolved, limit=1)
    assert report.units == 1 and report.calls == 5
    assert _count(env[2], "SELECT COUNT(DISTINCT unit_id) FROM judgments") == 1


def test_routing_below_review_threshold(env, tmp_path):
    packs = tmp_path / "packs2"
    shutil.copytree(PACKS_DIR, packs)
    path = packs / "core.yaml"
    data = yaml.safe_load(path.read_text())
    hook = data["elements"]["hook"]["questions"]
    hook["hook_type"]["review_threshold"] = 0.95  # confidence 0.9 -> human
    hook["hook_specificity"]["review_threshold"] = 0.5  # confidence 0.7 -> stays
    hook["names_pain"]["review_threshold"] = 0.25  # |0.8 - 0.5| = 0.3 -> stays
    hook["creates_urgency"]["review_threshold"] = 0.4  # 0.3 < 0.4 -> human
    path.write_text(yaml.safe_dump(data, sort_keys=False))
    routed = load_packs(["core"], packs_dir=packs)
    _add_unit(env[2], 0)
    with patch(POST, side_effect=FakeJev()):
        report = _judge(env, routed)
    rows = dict(env[2].execute("SELECT question_id, routed_to FROM judgments WHERE element = 'hook'").fetchall())
    assert rows == {
        "hook_type": "human", "hook_specificity": "none", "names_pain": "none",
        "creates_urgency": "human", "addresses_reader_directly": "none",
    }
    assert report.routed_to_human == 2


def test_loads_workspace_packs_by_default(env):
    ws, root, conn, run_id = env
    _add_unit(conn, 0)
    with patch(POST) as post:
        report = judge(conn, ws, run_id, ws_root=root, mode="pilot", dry_run=True)
    post.assert_not_called()
    assert report.pack_version == load_packs(ws.packs).pack_version


@pytest.mark.parametrize("kw", [{"concurrency": 0}, {"limit": 0}, {"mode": "everything"}])
def test_bad_arguments(env, resolved, kw):
    with pytest.raises(ValueError):
        _judge(env, resolved, **kw)


def test_judge_needs_a_priced_provider(env, resolved):
    ws, root, conn, run_id = env
    no_judge = ws.model_copy(update={"providers": {k: v for k, v in ws.providers.items() if k != "judge"}})
    with pytest.raises(UserError, match="judge"):
        _judge(env, resolved, ws=no_judge)


def test_token_bucket_spaces_requests():
    now = [0.0]

    def sleep(s):
        now[0] += s

    bucket = TokenBucket(35, clock=lambda: now[0], sleep=sleep)
    for _ in range(36):
        bucket.acquire()
    assert now[0] == pytest.approx(35 / 35)


def test_token_bucket_is_thread_safe():
    bucket = TokenBucket(500)
    stamps = []
    lock = threading.Lock()

    def go():
        for _ in range(10):
            bucket.acquire()
            with lock:
                stamps.append(time.monotonic())

    threads = [threading.Thread(target=go) for _ in range(4)]
    started = time.monotonic()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(stamps) == 40
    assert time.monotonic() - started >= 39 / 500 * 0.95


def test_rate_is_below_jev_limit():
    assert judge_mod.RATE_PER_SECOND == 35


TOKEN_POINTS = json.loads((Path(__file__).parent / "fixtures" / "jev_token_points.json").read_text())["points"]


def test_token_fixture_has_the_live_and_earlier_points():
    live = [p for p in TOKEN_POINTS if p["source"].startswith("live 2026-10-06")]
    assert len(live) == 13 and len(TOKEN_POINTS) == 15


@pytest.mark.parametrize("point", TOKEN_POINTS, ids=lambda p: p.get("element") or p["label"][:20])
def test_token_fit_never_underestimates_a_recorded_request_by_more_than_10pct(point):
    fitted = TOKEN_FIT.from_sizes(point["state_chars"], point["questions_chars"])
    assert fitted >= 0.9 * point["tokens"], (fitted, point["tokens"])
    # Reservations (fit x 1.5) cover every billed request.
    assert fitted * judge_mod.RESERVATION_FACTOR >= point["tokens"]


def test_token_fit_sizes_match_the_request_encoding():
    state = {"text": "Half your emails bounce."}
    qs = {"q": {"type": "noul", "instructions": "Is it?"}}
    assert TOKEN_FIT.tokens(state, qs) == TOKEN_FIT.from_sizes(len(json.dumps(state)), len(json.dumps(qs)))


def test_live_points_rebuild_to_the_recorded_sizes():
    # The live points were measured on core@2 requests; the current core pack must still produce
    # requests of a comparable size, or the fit needs re-measuring.
    resolved = load_packs(["core"])
    for point in TOKEN_POINTS:
        if "element" not in point:
            continue
        qs = {qid: q.jev() for qid, q in resolved.elements[point["element"]].items()
              if q.only_if is None}
        assert len(qs) == point["n_questions"], point["element"]


def test_reservation_is_one_and_a_half_times_the_fit():
    state, qs = {"text": "hello"}, {"q": {"type": "noul", "instructions": "Is it?"}}
    assert reservation_tokens(state, qs) == math.ceil(TOKEN_FIT.tokens(state, qs) * 1.5)
    assert estimate_tokens(state, qs) == math.ceil(TOKEN_FIT.tokens(state, qs))


# --- end to end with the real elements stage ---------------------------------------------------


@pytest.fixture
def acme(tmp_path):
    from adsaudit.stages.elements import build_elements
    from adsaudit.stages.normalize import normalize

    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {"stages": ["normalize", "elements", "judge"]})
        normalize(conn, ws, ACME / "raw", run_id, ws_root=root)
        build_elements(conn, ws, run_id, ws_root=root)
        yield ws, root, conn, run_id


def test_acme_elements_then_judge_end_to_end(acme, resolved, monkeypatch):
    ws, root, conn, run_id = acme
    monkeypatch.setattr(judge_mod, "RATE_PER_SECOND", 10_000)  # the limiter has its own tests
    rows = conn.execute("SELECT * FROM elements").fetchall()
    ready = [r for r in rows if r["payload"] is not None]
    with_candidates = [r for r in ready if r["candidates"] is not None]
    assert ready and with_candidates  # the Acme set exercises the two-step hook
    fake = FakeJev()
    with patch(POST, side_effect=fake):
        report = judge(conn, ws, run_id, ws_root=root, mode="pilot", resolved=resolved)
    assert report.stopped is None and report.failed == 0
    assert report.requests == len(ready) + len(with_candidates)
    assert report.calls + report.cache_hits == report.requests
    # Units with nothing to judge (e.g. the non-English ad) aren't counted as units with work.
    ready_units = {r["unit_id"] for r in ready}
    assert report.units == len(ready_units) < len({r["unit_id"] for r in rows})
    assert report.elements_skipped == sum(1 for r in rows if r["payload"] is None and r["unit_id"] in ready_units)

    # Every element with a payload has a current judgment for every question asked about it.
    current = {}
    for r in conn.execute(
        "SELECT j.unit_id, j.element, j.question_id FROM judgments j JOIN elements e "
        "ON e.unit_id = j.unit_id AND e.element = j.element AND e.payload_sha256 = j.state_sha256"
    ):
        current.setdefault((r["unit_id"], r["element"]), set()).add(r["question_id"])
    for row in ready:
        wanted = {qid for req in build_requests(row, resolved) for qid in req.questions}
        assert current.get((row["unit_id"], row["element"])) == wanted, (row["unit_id"], row["element"])
    assert not {k for k in current if k not in {(r["unit_id"], r["element"]) for r in ready}}

    # What Jev saw is exactly the stored payload (or the chosen candidate as the hook's text), never facts.
    sent_states = [b["state"] for b in fake.bodies]
    stored = {r["payload"] for r in ready}
    for state in sent_states:
        assert "facts" not in state
        if "candidates" in state:
            continue
        canonical = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        chosen_hook = "text" in state and any(state["text"] in json.loads(r["candidates"]).values() for r in with_candidates)
        assert canonical in stored or chosen_hook
    for row in with_candidates:
        assert {"candidates": json.loads(row["candidates"])} in sent_states

    # A rerun is fully judged already: no calls.
    with patch(POST) as post:
        again = judge(conn, ws, run_id, ws_root=root, mode="pilot", resolved=resolved)
    post.assert_not_called()
    assert again.requests == 0
