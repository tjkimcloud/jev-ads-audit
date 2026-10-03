from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Workspace
from adsaudit.errors import UserError
from adsaudit.ops.estimate import HEADROOM, EstimateConfigError, estimate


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
    # 2 brands x 10 ads = 20 ads; units are rounded up per line before pricing
    # apify:     20 ads                          x 0.005     = 0.100
    # vision:    ceil(20 x 1.3) = 26 images      x 0.002     = 0.052
    # firecrawl: ceil(20 x 0.3) = 6 pages        x 0.002     = 0.012
    # jev:       20 x 7 x 900 = 126000 tokens    x 0.042e-6  = 0.005292
    # synth:     2 profiles                      x 0.10      = 0.200
    # total 0.369292; gated = x 1.25 = 0.461615
    result = estimate(_ws(), "full")
    assert result.ads_by_channel == {"linkedin": 20}
    units = {i.key: i.units for i in result.items}
    assert units == {
        "apify_linkedin_ad": 20,
        "vision_image": 26,
        "firecrawl_page": 6,
        "jev_input_token": 126000,
        "claude_profile": 2,
    }
    assert result.total_usd == pytest.approx(0.369292)
    assert result.gated_total_usd == pytest.approx(0.461615)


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
    assert "anthropic" in result.over_budget  # (0.052 vision + 0.200 synth) x 1.25 = 0.315 > 0.1
    assert result.over_budget["anthropic"] == pytest.approx((0.315, 0.1))
    assert result.needs_confirmation is True  # gated 0.4616 > 0.3


def test_every_line_says_whether_its_price_is_published_or_estimated():
    assert {i.basis for i in estimate(_ws(), "full").items} <= {"published", "estimate"}


def test_example_workspace_estimates():
    root = Path(__file__).resolve().parents[1] / "examples" / "acme"
    assert estimate(load_workspace(root), "full").total_usd > 0


def _acme():
    return load_workspace(Path(__file__).resolve().parents[1] / "examples" / "acme")


def test_acme_pilot_is_cheaper_than_full_and_full_needs_confirmation():
    ws = _acme()
    assert estimate(ws, "pilot").total_usd < estimate(ws, "full").total_usd
    assert estimate(ws, "full").needs_confirmation is True


def test_uncapped_provider_listed_and_never_over_budget():
    ws = _ws(budgets={"per_run_usd": {"anthropic": 100.0}})
    result = estimate(ws, "full")
    assert result.uncapped == ("apify", "firecrawl", "jev")
    assert not set(result.uncapped) & set(result.over_budget)


def test_typo_budget_key_is_reported():
    ws = _ws(budgets={"per_run_usd": {"anthropik": 1.0, "apify": 5.0, "zzz": 1.0}})
    assert estimate(ws, "full").unknown_budget_keys == ("anthropik", "zzz")


def test_estimate_exactly_at_cap_after_padding_is_not_over():
    spend = sum(i.usd for i in estimate(_ws(), "full").items if i.provider == "anthropic")
    cap = spend * HEADROOM
    ok = estimate(_ws(budgets={"per_run_usd": {"anthropic": cap}}), "full")
    assert "anthropic" not in ok.over_budget
    under = estimate(_ws(budgets={"per_run_usd": {"anthropic": cap - 0.001}}), "full")
    assert "anthropic" in under.over_budget


def test_all_sampling_outside_meta_requires_explicit_count():
    ws = _ws(sampling={"linkedin": {"full_per_brand": "all"}})
    with pytest.raises(EstimateConfigError, match="set an explicit count for linkedin"):
        estimate(ws, "full")


def test_estimate_config_error_is_a_user_error():
    assert issubclass(EstimateConfigError, UserError)


def test_bad_mode_raises():
    with pytest.raises(EstimateConfigError, match="mode"):
        estimate(_ws(), "dry")  # type: ignore[arg-type]


def test_assumptions_used_names_meta_all_assumption_and_pre_pilot_note():
    ws = _ws(channels=["meta"], sampling={"meta": {"pilot_per_brand": "all", "full_per_brand": "all"}})
    used = estimate(ws, "full").assumptions_used
    assert "meta: 30 active ads/brand assumed (sampling 'all')" in used
    assert "volume ratios are pre-pilot estimates" in used
    assert estimate(_ws(), "full").assumptions_used == ("volume ratios are pre-pilot estimates",)


def test_all_outside_meta_rejected_for_both_modes_regardless_of_mode():
    ws = _ws(sampling={"linkedin": {"pilot_per_brand": 5, "full_per_brand": "all"}})
    for mode in ("pilot", "full"):
        with pytest.raises(EstimateConfigError, match="set an explicit count for linkedin"):
            estimate(ws, mode)


def test_result_mappings_are_read_only():
    result = estimate(_ws(budgets={"per_run_usd": {"anthropic": 0.1}}), "full")
    with pytest.raises(TypeError):
        result.ads_by_channel["linkedin"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        result.over_budget["x"] = (1.0, 2.0)  # type: ignore[index]
