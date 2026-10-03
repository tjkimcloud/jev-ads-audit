import logging
import math
import threading
from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.ops.costs import record_cost
from adsaudit.ops.manifest import start_run
from adsaudit.ops.spend_guard import BudgetExceeded, SpendGuard, bucket_for


def _ws(caps=None, meta_sampling=None):
    return Workspace.model_validate(
        {
            "name": "t",
            "subject": {"name": "Sub"},
            "brands": [
                {"name": "Sub", "role": "subject", "ids": {"meta": [{"id": "100000000000001", "kind": "page"}]}},
                {"name": "Comp", "role": "competitor"},
            ],
            "channels": ["meta", "linkedin"],
            "sampling": {"meta": meta_sampling or {"pilot_per_brand": "all", "full_per_brand": "all"}},
            "budgets": {"per_run_usd": caps if caps is not None else {"apify": 1.0}},
        }
    )


@pytest.fixture
def db(tmp_path):
    with database(tmp_path / "audit.db") as conn:
        yield conn


def test_budget_exceeded_is_a_user_error():
    assert issubclass(BudgetExceeded, UserError)


def test_spend_equal_to_the_cap_passes_and_a_cent_over_fails(db):
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "apify", "collect", 120, "ad", 0.60)
    guard = SpendGuard(db, run_id, _ws(), "full")
    guard.check("apify", 0.40)  # 0.60 + 0.40 == 1.00 cap: allowed
    with pytest.raises(BudgetExceeded, match="apify") as exc:
        guard.check("apify", 0.41)
    assert (exc.value.provider, exc.value.cap) == ("apify", 1.0)
    assert exc.value.spent == pytest.approx(0.60)


def test_float_noise_does_not_trip_the_boundary(db):
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "apify", "collect", 1, "ad", 0.1)
    record_cost(db, run_id, "apify", "collect", 1, "ad", 0.2)
    SpendGuard(db, run_id, _ws({"apify": 0.6}), "full").check("apify", 0.3)  # 0.1 + 0.2 + 0.3 = 0.6000000000000001


def test_allowance_is_cap_minus_recorded_spend_and_never_negative(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    assert guard.allowance("apify") == pytest.approx(1.0)
    record_cost(db, run_id, "apify", "collect", 120, "ad", 0.60)
    assert guard.allowance("apify") == pytest.approx(0.40)  # re-reads the ledger every time
    record_cost(db, run_id, "apify", "collect", 200, "ad", 1.00)
    assert guard.allowance("apify") == 0.0


def test_reconciled_actual_counts_when_higher_than_estimate(db):
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "apify", "collect", 100, "ad", 0.10, actual_usd=0.90)
    record_cost(db, run_id, "apify", "collect", 100, "ad", 0.20, actual_usd=0.05)
    assert SpendGuard(db, run_id, _ws({"apify": 2.0}), "full").allowance("apify") == pytest.approx(2.0 - 0.90 - 0.20)


def test_spend_is_isolated_per_run(db):
    other = start_run(db, "t", "competitor", {})
    record_cost(db, other, "apify", "collect", 200, "ad", 0.95)
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "jev", "judge", 1000, "input_token", 0.5)  # other provider, same run
    guard = SpendGuard(db, run_id, _ws(), "full")
    assert guard.allowance("apify") == pytest.approx(1.0)
    guard.check("apify", 1.0)


def test_unconfigured_cap_passes_and_warns_once_per_provider(db, caplog):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    with caplog.at_level(logging.WARNING, logger="adsaudit.ops.spend_guard"):
        guard.check("firecrawl", 1000.0)
        guard.check("firecrawl", 1000.0)
        assert guard.allowance("firecrawl") is None
        guard.check("anthropic", 1.0)
    assert guard.warnings == (
        "no per-run cap for firecrawl: spending is not limited",
        "no per-run cap for anthropic: spending is not limited",
    )
    assert [r.getMessage() for r in caplog.records] == list(guard.warnings)


def test_negative_cost_is_rejected(db):
    run_id = start_run(db, "t", "competitor", {})
    with pytest.raises(ValueError):
        SpendGuard(db, run_id, _ws(), "full").check("apify", -0.01)


def test_max_ads_for_meta_all_is_the_assumption_with_headroom(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    assert guard.max_ads("meta", "Sub") == 37  # floor(30 x 1.25)
    assert guard.max_ads("meta", "Comp") == 0  # no Meta ID: nothing to collect


def test_max_ads_with_an_explicit_count_is_that_count(db):
    run_id = start_run(db, "t", "competitor", {})
    ws = _ws(meta_sampling={"pilot_per_brand": 15, "full_per_brand": 80})
    assert SpendGuard(db, run_id, ws, "full").max_ads("meta", "Sub") == 80
    assert SpendGuard(db, run_id, ws, "pilot").max_ads("meta", "Sub") == 15


def test_max_ads_rejects_unknown_brand_and_handles_unconfigured_channel(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    with pytest.raises(ValueError, match="Nobody"):
        guard.max_ads("meta", "Nobody")
    assert guard.max_ads("google", "Sub") == 0  # channel not in the workspace


def test_bad_mode_is_rejected(db):
    run_id = start_run(db, "t", "competitor", {})
    with pytest.raises(ValueError, match="mode"):
        SpendGuard(db, run_id, _ws(), "dry")  # type: ignore[arg-type]


def test_mode_is_required(db):
    run_id = start_run(db, "t", "competitor", {})
    with pytest.raises(TypeError):
        SpendGuard(db, run_id, _ws())  # type: ignore[call-arg]


@pytest.mark.parametrize("bad", [math.inf, math.nan, -0.01])
def test_check_and_reserve_reject_non_finite_or_negative_cost_even_when_uncapped(db, bad):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    for provider in ("apify", "firecrawl"):  # capped and uncapped
        with pytest.raises(ValueError):
            guard.check(provider, bad)
        with pytest.raises(ValueError):
            guard.reserve(provider, bad)


def test_non_bucket_provider_names_are_rejected(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    for call in (
        lambda: guard.check("typesafe", 0.1),
        lambda: guard.allowance("typesafe"),
        lambda: guard.reserve("typesafe", 0.1),
        lambda: guard.spent("typesafe"),
    ):
        with pytest.raises(ValueError, match="typesafe.*jev"):
            call()
    with pytest.raises(ValueError, match="typesafe"):
        record_cost(db, run_id, "typesafe", "judge", 1, "input_token", 0.1)


def test_bucket_for_maps_roles_to_budget_buckets():
    acme = load_workspace(Path(__file__).resolve().parents[1] / "examples" / "acme")
    assert bucket_for("judge", acme) == "jev"
    assert bucket_for("meta_eu", acme) == "meta_api"
    assert bucket_for("meta_us", acme) == "apify"
    assert bucket_for("google", acme) == "serpapi"
    assert bucket_for("vision", acme) == "anthropic"
    with pytest.raises(ValueError, match="role"):
        bucket_for("typesafe", acme)


@pytest.mark.parametrize("estimated, actual", [(-0.5, None), (math.nan, None), (0.1, -0.1), (0.1, math.inf)])
def test_record_cost_rejects_negative_or_non_finite_costs(db, estimated, actual):
    run_id = start_run(db, "t", "competitor", {})
    with pytest.raises(ValueError):
        record_cost(db, run_id, "apify", "collect", 1, "ad", estimated, actual_usd=actual)


def test_negative_rows_already_in_the_ledger_count_as_zero(db):
    run_id = start_run(db, "t", "competitor", {})
    db.execute(  # e.g. a credit typed in by hand; must not raise the allowance
        "INSERT INTO costs (run_id, provider, stage, units, unit, estimated_usd, actual_usd, at) "
        "VALUES (?, 'apify', 'collect', 1, 'ad', -5, -5, 'x')",
        (run_id,),
    )
    record_cost(db, run_id, "apify", "collect", 1, "ad", 0.25)
    assert SpendGuard(db, run_id, _ws(), "full").allowance("apify") == pytest.approx(0.75)


def test_reserve_holds_budget_until_commit_or_release(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    first = guard.reserve("apify", 0.6, stage="collect")
    assert guard.allowance("apify") == pytest.approx(0.4)
    with pytest.raises(BudgetExceeded):
        guard.reserve("apify", 0.6)
    guard.release(first)
    assert guard.allowance("apify") == pytest.approx(1.0)
    second = guard.reserve("apify", 0.6, stage="collect")
    guard.commit(second, 80, "ad", 0.5)
    row = db.execute("SELECT stage, units, unit, estimated_usd FROM costs WHERE cost_id = ?", (second,)).fetchone()
    assert tuple(row) == ("collect", 80, "ad", 0.5)
    assert guard.allowance("apify") == pytest.approx(0.5)
    with pytest.raises(ValueError, match="pending"):
        guard.commit(second, 80, "ad", 0.5)  # already committed
    with pytest.raises(ValueError, match="pending"):
        guard.release(second)


def test_commit_over_the_reservation_is_recorded_with_a_warning(db, caplog):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    cost_id = guard.reserve("apify", 0.2)
    with caplog.at_level(logging.WARNING, logger="adsaudit.ops.spend_guard"):
        guard.commit(cost_id, 100, "ad", 0.3)
    assert guard.spent("apify") == pytest.approx(0.3)
    assert any("exceeded its reservation" in w for w in guard.warnings)
    assert any("exceeded its reservation" in r.getMessage() for r in caplog.records)


def test_reservations_belong_to_their_run(db):
    other = start_run(db, "t", "competitor", {})
    cost_id = SpendGuard(db, other, _ws(), "full").reserve("apify", 0.1)
    run_id = start_run(db, "t", "competitor", {})
    with pytest.raises(ValueError):
        SpendGuard(db, run_id, _ws(), "full").release(cost_id)


def test_commit_rejects_reserved_unit_and_bad_cost(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws(), "full")
    cost_id = guard.reserve("apify", 0.1)
    with pytest.raises(ValueError):
        guard.commit(cost_id, 1, "reserved", 0.1)
    with pytest.raises(ValueError):
        guard.commit(cost_id, 1, "ad", math.nan)


def test_concurrent_reservations_cannot_both_fit_under_the_cap(tmp_path):
    path = tmp_path / "audit.db"
    with database(path) as conn:
        run_id = start_run(conn, "t", "competitor", {})
    barrier = threading.Barrier(2)
    results: list[object] = []

    def worker():
        with database(path) as conn:
            guard = SpendGuard(conn, run_id, _ws(), "full")
            barrier.wait()
            try:
                results.append(guard.reserve("apify", 0.6))
            except BudgetExceeded as e:
                results.append(e)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(type(r).__name__ for r in results) == ["BudgetExceeded", "int"]
    with database(path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM costs").fetchone()[0] == 1
