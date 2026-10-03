import logging

import pytest

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.errors import UserError
from adsaudit.ops.costs import record_cost
from adsaudit.ops.manifest import start_run
from adsaudit.ops.spend_guard import BudgetExceeded, SpendGuard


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
    guard = SpendGuard(db, run_id, _ws())
    guard.check("apify", 0.40)  # 0.60 + 0.40 == 1.00 cap: allowed
    with pytest.raises(BudgetExceeded, match="apify") as exc:
        guard.check("apify", 0.41)
    assert (exc.value.provider, exc.value.cap) == ("apify", 1.0)
    assert exc.value.spent == pytest.approx(0.60)


def test_float_noise_does_not_trip_the_boundary(db):
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "apify", "collect", 1, "ad", 0.1)
    record_cost(db, run_id, "apify", "collect", 1, "ad", 0.2)
    SpendGuard(db, run_id, _ws({"apify": 0.6})).check("apify", 0.3)  # 0.1 + 0.2 + 0.3 = 0.6000000000000001


def test_allowance_is_cap_minus_recorded_spend_and_never_negative(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws())
    assert guard.allowance("apify") == pytest.approx(1.0)
    record_cost(db, run_id, "apify", "collect", 120, "ad", 0.60)
    assert guard.allowance("apify") == pytest.approx(0.40)  # re-reads the ledger every time
    record_cost(db, run_id, "apify", "collect", 200, "ad", 1.00)
    assert guard.allowance("apify") == 0.0


def test_reconciled_actual_counts_when_higher_than_estimate(db):
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "apify", "collect", 100, "ad", 0.10, actual_usd=0.90)
    record_cost(db, run_id, "apify", "collect", 100, "ad", 0.20, actual_usd=0.05)
    assert SpendGuard(db, run_id, _ws({"apify": 2.0})).allowance("apify") == pytest.approx(2.0 - 0.90 - 0.20)


def test_spend_is_isolated_per_run(db):
    other = start_run(db, "t", "competitor", {})
    record_cost(db, other, "apify", "collect", 200, "ad", 0.95)
    run_id = start_run(db, "t", "competitor", {})
    record_cost(db, run_id, "jev", "judge", 1000, "input_token", 0.5)  # other provider, same run
    guard = SpendGuard(db, run_id, _ws())
    assert guard.allowance("apify") == pytest.approx(1.0)
    guard.check("apify", 1.0)


def test_unconfigured_cap_passes_and_warns_once_per_provider(db, caplog):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws())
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
        SpendGuard(db, run_id, _ws()).check("apify", -0.01)


def test_max_ads_for_meta_all_is_the_assumption_with_headroom(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws())
    assert guard.max_ads("meta", "Sub") == 37  # floor(30 x 1.25)
    assert guard.max_ads("meta", "Comp") == 0  # no Meta ID: nothing to collect


def test_max_ads_with_an_explicit_count_is_that_count(db):
    run_id = start_run(db, "t", "competitor", {})
    ws = _ws(meta_sampling={"pilot_per_brand": 15, "full_per_brand": 80})
    assert SpendGuard(db, run_id, ws).max_ads("meta", "Sub") == 80
    assert SpendGuard(db, run_id, ws, mode="pilot").max_ads("meta", "Sub") == 15


def test_max_ads_rejects_unknown_brand_and_handles_unconfigured_channel(db):
    run_id = start_run(db, "t", "competitor", {})
    guard = SpendGuard(db, run_id, _ws())
    with pytest.raises(ValueError, match="Nobody"):
        guard.max_ads("meta", "Nobody")
    assert guard.max_ads("google", "Sub") == 0  # channel not in the workspace


def test_bad_mode_is_rejected(db):
    run_id = start_run(db, "t", "competitor", {})
    with pytest.raises(ValueError, match="mode"):
        SpendGuard(db, run_id, _ws(), mode="dry")  # type: ignore[arg-type]
