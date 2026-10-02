from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Workspace
from adsaudit.ops.estimate import estimate


def _ws(**overrides):
    data = {
        "name": "t",
        "subject": {"name": "Sub"},
        "brands": [{"name": "Sub", "role": "subject"}, {"name": "Comp", "role": "competitor"}],
        "channels": ["linkedin"],
        "sampling": {"linkedin": {"pilot_per_brand": 5, "full_per_brand": 10}},
    }
    data.update(overrides)
    return Workspace.model_validate(data)


def test_full_estimate_matches_hand_calculation():
    # 2 brands x 10 ads = 20 ads
    # apify:     20 x 0.005               = 0.100
    # vision:    20 x 1.3 x 0.002         = 0.052
    # firecrawl: 20 x 0.3 x 0.002         = 0.012
    # jev:       20 x 7 x 900 x 0.042e-6  = 0.005292
    # synth:     2 brands x 0.10          = 0.200
    result = estimate(_ws(), "full")
    assert result.ads_by_channel == {"linkedin": 20}
    assert result.total_usd == pytest.approx(0.369292)


def test_pilot_uses_pilot_sample_and_skips_synthesis():
    result = estimate(_ws(), "pilot")
    assert result.ads_by_channel == {"linkedin": 10}
    assert all(item.stage != "synth" for item in result.items)


def test_all_active_uses_stated_assumption():
    ws = _ws(channels=["meta"], sampling={"meta": {"pilot_per_brand": "all", "full_per_brand": "all"}})
    assert estimate(ws, "full").ads_by_channel == {"meta": 60}  # 30 assumed per brand x 2


def test_google_is_billed_per_call_not_per_ad():
    ws = _ws(channels=["google"], sampling={"google": {"full_per_brand": 120}})
    google = [i for i in estimate(ws, "full").items if i.provider == "serpapi"]
    assert google[0].units == 6  # ceil(120 / 50) = 3 calls per brand x 2 brands


def test_chatgpt_collection_is_free():
    ws = _ws(channels=["chatgpt"], sampling={"chatgpt": {"full_per_brand": 10}})
    assert not [i for i in estimate(ws, "full").items if i.stage == "collect"]


def test_budget_caps_and_confirmation():
    ws = _ws(budgets={"per_run_usd": {"anthropic": 0.1}, "confirm_above_usd": 0.3})
    result = estimate(ws, "full")
    assert "anthropic" in result.over_budget  # 0.052 vision + 0.200 synth = 0.252 > 0.1
    assert result.over_budget["anthropic"][0] == pytest.approx(0.252)
    assert result.needs_confirmation is True


def test_every_line_says_whether_its_price_is_published_or_estimated():
    assert {i.basis for i in estimate(_ws(), "full").items} <= {"published", "estimate"}


def test_example_workspace_estimates():
    root = Path(__file__).resolve().parents[1] / "examples" / "acme"
    assert estimate(load_workspace(root), "full").total_usd > 0
