"""The collect stage end to end with fake Apify sessions: plan, guard, files, failures, canary, runner."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.ops.manifest import start_run
from adsaudit.ops.spend_guard import BudgetExceeded, SpendGuard
from adsaudit.paths import WorkspacePaths
from adsaudit.sources.apify import ApifyClient
from adsaudit.sources.apify_actor import ApifyCollector
from adsaudit.sources.apify_google import GoogleMapper
from adsaudit.sources.apify_linkedin import LinkedInMapper
from adsaudit.sources.apify_meta import MetaMapper
from adsaudit.sources.base import CanaryHalt
from adsaudit.stages.collect import collect, plan_collect
from adsaudit.stages.runner import RunOptions, run_pipeline
from tests.apify_fakes import TOKEN, FakeResponse, FakeSession, run_data

FIX = Path(__file__).parent / "fixtures" / "apify"
NOW = datetime(2026, 10, 20, tzinfo=UTC)


def items(name):
    return json.loads((FIX / f"{name}_items.json").read_text())


def workspace(**over) -> Workspace:
    data = {
        "name": "fixture",
        "subject": {"name": "Acme Data"},
        "brands": [
            {"name": "Acme Data", "role": "subject", "ids": {
                "linkedin": [{"id": "100200999", "kind": "page", "verified": False}]}},
            {"name": "Globex Leads", "role": "competitor", "ids": {
                "linkedin": [{"id": "100200300", "kind": "page", "verified": True}],
                "meta": [{"id": "100000000000002", "kind": "page", "verified": True}],
                "google": [{"id": "AR00000000000000000002", "kind": "legal_entity", "verified": True}]}},
        ],
        "channels": ["linkedin", "meta", "google", "chatgpt"],
        "regions": ["US"],
        "sampling": {"linkedin": {"pilot_per_brand": 15, "full_per_brand": 100},
                     "meta": {"pilot_per_brand": "all", "full_per_brand": "all"},
                     "google": {"pilot_per_brand": 3, "full_per_brand": 100}},
        "providers": {"linkedin": "apify", "meta_us": "apify", "meta_eu": "meta_api", "google": "apify"},
        "budgets": {"per_run_usd": {"apify": 5.0}, "confirm_above_usd": 100.0},
    }
    data.update(over)
    return Workspace.model_validate(data)


# --- plan --------------------------------------------------------------------------------------


def test_plan_collects_only_verified_ids_and_lists_the_rest():
    plan = plan_collect(workspace(), "pilot")
    assert [(i.brand, i.channel, i.region, i.limit) for i in plan.items] == [
        ("Globex Leads", "linkedin", None, 15), ("Globex Leads", "meta", "US", 37), ("Globex Leads", "google", "US", 3)]
    assert plan.unverified == ["Acme Data / linkedin / 100200999 (page)"]
    assert any("chatgpt" in n for n in plan.not_collected)
    assert plan.est_usd == pytest.approx(15 * 0.0015 + 37 * 0.0058 + 3 * 0.0019)
    assert any("not verified" in line for line in plan.lines())


def test_plan_regions_and_providers_without_collectors():
    plan = plan_collect(workspace(regions=["US", "DE"]), "full", channels=["meta"])
    assert [(i.channel, i.region) for i in plan.items] == [("meta", "US")]  # EU goes to meta_api
    assert plan.not_collected == ["meta EU: provider meta_api for providers.meta_eu has no collector yet"]


def test_plan_filters_and_rejects_unknown_names():
    plan = plan_collect(workspace(), "pilot", channels=["google"], brands=["Globex Leads"])
    assert [i.channel for i in plan.items] == ["google"]
    with pytest.raises(UserError, match="unknown channel"):
        plan_collect(workspace(), "pilot", channels=["tiktok"])
    with pytest.raises(UserError, match="unknown brand"):
        plan_collect(workspace(), "pilot", brands=["Hooli"])


# --- collector + stage -------------------------------------------------------------------------


def session_for(actor: str, data: list, usage=0.012) -> FakeSession:
    s = FakeSession()
    s.add("POST", f"/actors/{actor}/runs", FakeResponse(201, run_data("RUNNING", usage=None)))
    s.add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data("SUCCEEDED", usage=usage)))
    s.add("GET", "/datasets/DS1/items", FakeResponse(200, data))
    return s


def collector(mapper, session, ws):
    client = ApifyClient(TOKEN, session=session, sleep=lambda s: None)
    return ApifyCollector(client, mapper, ws, now=NOW)


@pytest.fixture
def db(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    with database(root / "audit.db") as conn:
        yield root, conn


def _run(conn, ws, plan, collectors, root, **kw):
    run_id = start_run(conn, ws.name, "competitor", {})
    guard = SpendGuard(conn, run_id, ws, plan.mode)
    return run_id, guard, collect(conn, ws, run_id, plan, ws_root=root, collectors=collectors, guard=guard, **kw)


def test_collect_writes_raw_files_records_failures_and_cost(db):
    root, conn = db
    ws = workspace()
    plan = plan_collect(ws, "pilot", channels=["linkedin", "meta", "google"])
    sessions = {
        "linkedin": session_for("memo23~linkedin-ads-scraper", items("linkedin"), usage=0.009),
        "meta": session_for("apify~facebook-ads-scraper", items("meta"), usage=0.02),
        "google": session_for("silva95gustavo~google-ads-scraper", items("google"), usage=None),
    }
    mappers = {"linkedin": LinkedInMapper(), "meta": MetaMapper(), "google": GoogleMapper()}
    collectors = {ch: collector(mappers[ch], sessions[ch], ws) for ch in sessions}
    run_id, guard, report = _run(conn, ws, plan, collectors, root)

    raw = WorkspacePaths(root).raw / run_id
    assert report.raw_dir == raw
    names = sorted(p.name for p in raw.glob("*.json"))
    # linkedin: 8 items, 3 bad; meta: 6 items, 2 bad; google: limit 3 -> only 3 items read, all good
    assert len(names) == 5 + 4 + 3 == report.collected == report.files
    assert "linkedin_7100000001.json" in names and "google_CR00000000000000000003.json" in names
    assert report.skipped_items == 5 and report.failed_batches == 0
    google_read = sessions["google"].calls[-1]
    assert google_read.params["limit"] == 3  # the sample cap reaches the dataset read
    fails = conn.execute("SELECT stage, record, error, outcome FROM failures WHERE run_id = ?", (run_id,)).fetchall()
    assert len(fails) == 5 and all(f["stage"] == "collect" and f["outcome"] == "skipped" for f in fails)
    assert ("linkedin:#6", "adId: missing") in [(f["record"], f["error"]) for f in fails]
    costs = conn.execute("SELECT provider, stage, units, unit, estimated_usd FROM costs WHERE run_id = ?", (run_id,)).fetchall()
    # reported usage wins; google reported none, so 3 ads x list price
    assert sorted(round(c["estimated_usd"], 6) for c in costs) == sorted([0.009, 0.02, round(3 * 0.0019, 6)])
    assert all(c["provider"] == "apify" and c["unit"] == "ad" for c in costs)
    assert report.cost_usd == pytest.approx(0.009 + 0.02 + 3 * 0.0019)
    record = json.loads((raw / "meta_8100000001.json").read_text())
    assert record["provenance"]["source"] == "apify"
    assert record["provenance"]["filters"]["actor"] == "apify/facebook-ads-scraper"
    assert record["provenance"]["filters"]["unmapped"]["placements"] == ["facebook", "instagram"]
    log = json.loads((root / "collect" / f"{run_id}.json").read_text())
    li_counts = next(c for c in log["counts"] if c["channel"] == "linkedin")
    assert (li_counts["requested"], li_counts["returned"], li_counts["collected"], li_counts["available"]) == (15, 8, 5, "8")
    g_counts = next(c for c in log["counts"] if c["channel"] == "google")
    assert g_counts["available"] == ">=3"


def test_start_input_carries_spend_caps(db):
    root, conn = db
    ws = workspace()
    plan = plan_collect(ws, "pilot", channels=["google"])
    s = session_for("silva95gustavo~google-ads-scraper", items("google")[:2])
    _run(conn, ws, plan, {"google": collector(GoogleMapper(), s, ws)}, root)
    start = s.calls[0]
    assert start.params["maxItems"] == 3
    # reservation x headroom, floored at a cent (actors set a minimal maxTotalChargeUsd)
    assert start.params["maxTotalChargeUsd"] == max(round(3 * 0.0019 * 1.25, 4), 0.01)
    assert start.json["resultsLimit"] == 3


def test_budget_cap_stops_before_any_provider_call(db):
    root, conn = db
    ws = workspace(budgets={"per_run_usd": {"apify": 0.001}})
    plan = plan_collect(ws, "pilot", channels=["meta"])
    s = FakeSession()
    with pytest.raises(BudgetExceeded):
        _run(conn, ws, plan, {"meta": collector(MetaMapper(), s, ws)}, root)
    assert s.calls == []
    assert conn.execute("SELECT COUNT(*) FROM costs").fetchone()[0] == 0  # nothing reserved is left behind


def test_failed_run_is_recorded_and_the_next_batch_carries_on(db):
    root, conn = db
    ws = workspace()
    plan = plan_collect(ws, "pilot", channels=["linkedin", "google"])
    bad = FakeSession()
    bad.add("POST", "/actors/memo23~linkedin-ads-scraper/runs", FakeResponse(201, run_data("RUNNING", usage=None)))
    bad.add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data("FAILED", usage=0.001, message="blocked")))
    good = session_for("silva95gustavo~google-ads-scraper", items("google")[:1])
    collectors = {"linkedin": collector(LinkedInMapper(), bad, ws), "google": collector(GoogleMapper(), good, ws)}
    run_id, _, report = _run(conn, ws, plan, collectors, root)
    assert report.failed_batches == 1 and report.collected == 1
    fail = conn.execute("SELECT record, error FROM failures WHERE run_id = ?", (run_id,)).fetchone()
    assert fail["record"] == "Globex Leads / linkedin" and "FAILED" in fail["error"]
    # the failed run's reported usage is still on the ledger
    assert conn.execute("SELECT COUNT(*) FROM costs WHERE estimated_usd = 0.001").fetchone()[0] == 1


def test_unverified_ids_are_never_sent_to_the_provider(db):
    root, conn = db
    ws = workspace()
    ws.brands[0].ids  # Acme's only LinkedIn ID is unverified
    plan = plan_collect(ws, "pilot", channels=["linkedin"], brands=["Acme Data"])
    assert plan.items == []
    s = FakeSession()
    _, _, report = _run(conn, ws, plan, {"linkedin": collector(LinkedInMapper(), s, ws)}, root)
    assert s.calls == [] and report.collected == 0


def test_lookback_drops_old_ads(db):
    root, conn = db
    ws = workspace(sampling={"linkedin": {"pilot_per_brand": 15, "full_per_brand": 100, "lookback_months": 3}})
    plan = plan_collect(ws, "pilot", channels=["linkedin"])
    s = session_for("memo23~linkedin-ads-scraper", items("linkedin")[:2])  # last seen 2026-07-25 and 2026-06-30
    coll = collector(LinkedInMapper(), s, ws)
    _, _, report = _run(conn, ws, plan, {"linkedin": coll}, root)
    assert report.collected == 1
    assert any("lookback" in n for n in report.counts[0]["notes"])


def test_canary_halts_when_a_field_goes_missing(db):
    root, conn = db
    ws = workspace()
    plan = plan_collect(ws, "pilot", channels=["meta"])
    good = [dict(items("meta")[1], adArchiveID=str(9000 + i), adArchiveId=str(9000 + i)) for i in range(6)]
    _run(conn, ws, plan, {"meta": collector(MetaMapper(), session_for("apify~facebook-ads-scraper", good), ws)}, root)
    broken = [dict(g, snapshot=dict(g["snapshot"], body={"text": None})) for g in good]
    with pytest.raises(CanaryHalt, match="body"):
        _run(conn, ws, plan, {"meta": collector(MetaMapper(), session_for("apify~facebook-ads-scraper", broken), ws)}, root)
    # --ignore-canary carries on, with a warning
    _, _, report = _run(conn, ws, plan, {"meta": collector(MetaMapper(), session_for("apify~facebook-ads-scraper", broken), ws)},
                        root, ignore_canary=True)
    assert any("body" in w for w in report.warnings)


# --- runner ------------------------------------------------------------------------------------


def _ws_dir(tmp_path, ws: Workspace) -> WorkspacePaths:
    import yaml
    root = tmp_path / "wsdir"
    root.mkdir(exist_ok=True)
    (root / "workspace.yaml").write_text(yaml.safe_dump(ws.model_dump(mode="json"), sort_keys=False))
    return WorkspacePaths(root)


def test_dry_run_makes_no_calls_and_starts_no_run(tmp_path):
    ws = workspace()
    paths = _ws_dir(tmp_path, ws)
    called = []
    lines = []
    result = run_pipeline(paths, ws, RunOptions(stages=("collect", "normalize"), dry_run=True,
                                                collector_factory=lambda w, p: called.append(1) or {}),
                          confirm=lambda p: True, out=lines.append)
    assert result is None and called == [] and not paths.db.exists()
    assert any("Collect plan" in line for line in lines) and any("Dry run" in line for line in lines)


def test_runner_collects_then_normalizes_the_collected_folder(tmp_path):
    ws = workspace()
    paths = _ws_dir(tmp_path, ws)
    factory = lambda w, p: {"google": collector(  # noqa: E731
        GoogleMapper(), session_for("silva95gustavo~google-ads-scraper", items("google")[:3]), w)}
    lines = []
    run_id = run_pipeline(paths, ws, RunOptions(stages=("collect", "normalize"), channels=["google"], yes=True,
                                                collector_factory=factory), confirm=lambda p: False, out=lines.append)
    with database(paths.db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ads").fetchone()[0] == 3
        assert conn.execute("SELECT status FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0] == "succeeded"
        manifest = json.loads(conn.execute("SELECT manifest FROM runs WHERE run_id = ?", (run_id,)).fetchone()[0])
    assert manifest["collect"]["channels"] == ["google"]
    assert any(line.startswith("collect:") for line in lines)


def test_runner_asks_before_an_expensive_collect(tmp_path):
    ws = workspace(budgets={"per_run_usd": {"apify": 5.0}, "confirm_above_usd": 0.0})
    paths = _ws_dir(tmp_path, ws)
    asked = []
    with pytest.raises(UserError, match="not confirmed"):
        run_pipeline(paths, ws, RunOptions(stages=("collect",), collector_factory=lambda w, p: {}),
                     confirm=lambda p: asked.append(p) or False, out=lambda line: None)
    assert asked and not paths.db.exists()


def test_raw_cannot_be_combined_with_collect(tmp_path):
    ws = workspace()
    with pytest.raises(UserError, match="--raw"):
        run_pipeline(_ws_dir(tmp_path, ws), ws, RunOptions(stages=("collect",), raw_dir=tmp_path),
                     confirm=lambda p: True, out=lambda line: None)


def test_missing_token_fails_before_the_run_starts(tmp_path, monkeypatch):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    ws = workspace()
    paths = _ws_dir(tmp_path, ws)
    with pytest.raises(UserError, match="APIFY_TOKEN"):
        run_pipeline(paths, ws, RunOptions(stages=("collect",), yes=True), confirm=lambda p: True, out=lambda line: None)
    assert not paths.db.exists()
