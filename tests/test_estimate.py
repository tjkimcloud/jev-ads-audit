from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.config.schema import Channel, Workspace
from adsaudit.errors import UserError
from adsaudit.ops.estimate import HEADROOM, EstimateConfigError, estimate


PROVIDERS = {
    "linkedin": "apify",
    "meta_us": "apify",
    "meta_eu": "meta_api",
    "google": "serpapi",
    "pages": "firecrawl",
    "vision": "anthropic",
    "judge": "typesafe",
}

_ALL_IDS = {
    "linkedin": [{"id": "x-page", "kind": "page"}],
    "meta": [{"id": "100000000000009", "kind": "page"}],
    "google": [{"id": "AR00000000000000000009", "kind": "legal_entity"}],
    "chatgpt": [{"id": "X Brand", "kind": "display_name"}],
}


def _ws(**overrides):
    # Both brands have an ID on every channel, so every brand is counted (follow-up 3b).
    data = {
        "name": "t",
        "subject": {"name": "Sub"},
        "brands": [
            {"name": "Sub", "role": "subject", "ids": _ALL_IDS},
            {"name": "Comp", "role": "competitor", "ids": _ALL_IDS},
        ],
        "channels": ["linkedin"],
        "sampling": {"linkedin": {"pilot_per_brand": 5, "full_per_brand": 10}},
        "providers": PROVIDERS,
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


# --- provider- and region-aware pricing (B1 follow-ups 1, 2, 3b) ---------------------------


def _keys(result):
    return {i.key: i for i in result.items}


@pytest.mark.parametrize(
    ("channel", "regions", "providers", "expected"),
    [
        ("linkedin", ["US"], {}, {"apify_linkedin_ad"}),
        ("meta", ["US"], {}, {"apify_meta_ad"}),
        ("meta", ["DE"], {}, {"meta_api_ad"}),
        ("meta", ["UK"], {}, {"meta_api_ad"}),
        ("meta", ["gb"], {}, {"meta_api_ad"}),
        ("meta", ["US", "FR"], {}, {"apify_meta_ad", "meta_api_ad"}),
        ("meta", ["DE"], {"meta_eu": "apify"}, {"apify_meta_ad"}),
        ("google", ["US"], {}, {"serpapi_call"}),
        ("google", ["US"], {"google": "apify"}, {"apify_google_ad"}),
        ("chatgpt", ["US"], {}, set()),
    ],
)
def test_provider_resolution_table(channel, regions, providers, expected):
    ws = _ws(
        channels=[channel],
        regions=regions,
        sampling={channel: {"full_per_brand": 10}},
        providers={**PROVIDERS, **providers},
    )
    collect = {i.key for i in estimate(ws, "full").items if i.stage == "collect"}
    assert collect == expected


def test_google_on_apify_lands_in_the_apify_bucket():
    ws = _ws(channels=["google"], sampling={"google": {"full_per_brand": 10}}, providers={**PROVIDERS, "google": "apify"})
    item = _keys(estimate(ws, "full"))["apify_google_ad"]
    assert item.provider == "apify"
    assert item.units == 20  # billed per ad: 2 brands x 10 ads x 1 region


def test_meta_eu_on_the_official_api_costs_nothing():
    ws = _ws(channels=["meta"], regions=["DE"], sampling={"meta": {"full_per_brand": 10}})
    result = estimate(ws, "full")
    item = _keys(result)["meta_api_ad"]
    assert (item.provider, item.units, item.usd, item.basis) == ("meta_api", 20, 0.0, "published")
    assert "meta_api" not in result.uncapped  # nothing to cap


def test_unknown_provider_for_a_channel_fails_loudly():
    ws = _ws(providers={**PROVIDERS, "linkedin": "scrapezilla"})
    with pytest.raises(EstimateConfigError, match="providers.linkedin.*scrapezilla"):
        estimate(ws, "full")


def test_unknown_provider_is_rejected_even_when_its_channel_is_unused():
    ws = _ws(providers={**PROVIDERS, "google": "scrapezilla"})  # channels: linkedin only
    with pytest.raises(EstimateConfigError, match="scrapezilla"):
        estimate(ws, "full")


def test_unknown_provider_key_fails_loudly():
    ws = _ws(providers={**PROVIDERS, "meta": "apify"})  # should be meta_us / meta_eu
    with pytest.raises(EstimateConfigError, match="unknown providers key.*meta"):
        estimate(ws, "full")


def test_missing_provider_for_a_used_role_fails_loudly():
    providers = {k: v for k, v in PROVIDERS.items() if k != "vision"}
    with pytest.raises(EstimateConfigError, match="providers.vision"):
        estimate(_ws(providers=providers), "full")


def test_missing_provider_for_an_unused_role_is_fine():
    providers = {k: v for k, v in PROVIDERS.items() if k not in ("google", "meta_us", "meta_eu")}
    assert estimate(_ws(providers=providers), "full").total_usd > 0


def test_meta_eu_provider_only_needed_when_an_eu_region_is_configured():
    providers = {k: v for k, v in PROVIDERS.items() if k != "meta_eu"}
    ws = _ws(channels=["meta"], sampling={"meta": {"full_per_brand": 10}}, providers=providers)
    estimate(ws, "full")  # US only: fine
    with pytest.raises(EstimateConfigError, match="providers.meta_eu"):
        estimate(ws.model_copy(update={"regions": ["US", "IT"]}), "full")


def test_regions_multiply_serpapi_calls_with_eu_counted_once():
    # US, CA and one EU unit (DE, FR and UK collapse into it) = 3 region units
    ws = _ws(channels=["google"], regions=["US", "CA", "DE", "FR", "UK"], sampling={"google": {"full_per_brand": 10}})
    result = estimate(ws, "full")
    assert _keys(result)["serpapi_call"].units == 6  # 2 brands x ceil(10/50)=1 call x 3 units
    assert result.ads_by_channel == {"google": 60}  # 2 brands x 10 ads x 3 units


def test_regions_multiply_apify_google_ads():
    ws = _ws(
        channels=["google"],
        regions=["US", "DE"],
        sampling={"google": {"full_per_brand": 10}},
        providers={**PROVIDERS, "google": "apify"},
    )
    assert _keys(estimate(ws, "full"))["apify_google_ad"].units == 40  # 2 brands x 10 x 2 units


def test_linkedin_is_not_multiplied_by_region():
    ws = _ws(regions=["US", "CA", "DE"])
    assert estimate(ws, "full").ads_by_channel == {"linkedin": 20}


def test_duplicate_regions_count_once():
    ws = _ws(channels=["google"], regions=["US", "us", "DE", "DE"], sampling={"google": {"full_per_brand": 10}})
    assert _keys(estimate(ws, "full"))["serpapi_call"].units == 4  # US + EU


def test_empty_regions_is_a_config_error():
    with pytest.raises(EstimateConfigError, match="regions"):
        estimate(_ws(regions=[]), "full")


def test_google_search_ads_have_no_images():
    from adsaudit.ops.estimate import ASSUMPTIONS

    assert ASSUMPTIONS.google_search_assets_per_ad == 0
    # Google's per-brand sample spans search, YouTube and display; only the non-search share has images.
    expected = (1 - ASSUMPTIONS.google_search_share) * ASSUMPTIONS.google_non_search_assets_per_ad
    assert ASSUMPTIONS.assets_per_ad[Channel.GOOGLE] == pytest.approx(expected)
    ws = _ws(channels=["google"], sampling={"google": {"full_per_brand": 10}})
    # 20 ads x 0.65 = 13 images (a LinkedIn sample of the same size would need 26)
    assert _keys(estimate(ws, "full"))["vision_image"].units == 13


def test_all_search_google_has_no_vision_cost(monkeypatch):
    from adsaudit.ops import estimate as est

    monkeypatch.setattr(est, "ASSUMPTIONS", est.Assumptions(google_search_share=1.0))
    ws = _ws(channels=["google"], sampling={"google": {"full_per_brand": 10}})
    assert "vision_image" not in _keys(est.estimate(ws, "full"))


def test_chatgpt_capture_has_one_image_and_one_page():
    ws = _ws(channels=["chatgpt"], sampling={"chatgpt": {"full_per_brand": 10}})
    items = _keys(estimate(ws, "full"))
    assert items["vision_image"].units == 20
    assert items["firecrawl_page"].units == 20


def test_google_mix_and_region_units_are_listed_as_assumptions():
    ws = _ws(channels=["google"], regions=["US", "UK"], sampling={"google": {"full_per_brand": 10}})
    used = estimate(ws, "full").assumptions_used
    assert "google: 50% of ads assumed search (no image); 0.65 images/ad" in used
    assert "regions US, EU (EU/UK regions collected once): meta and google collected per region" in used


def test_brands_without_an_id_are_not_counted_and_are_listed():
    ws = _ws(
        channels=["linkedin", "meta"],
        sampling={"linkedin": {"full_per_brand": 10}, "meta": {"full_per_brand": 10}},
        brands=[
            {"name": "Sub", "role": "subject", "ids": {"linkedin": [{"id": "sub", "kind": "page"}]}},
            {"name": "Comp", "role": "competitor", "ids": {"meta": []}},  # an empty list is no ID
            {"name": "Other", "role": "competitor", "ids": _ALL_IDS},
        ],
    )
    result = estimate(ws, "full")
    assert result.ads_by_channel == {"linkedin": 20, "meta": 10}
    assert result.brands_without_ids == {"linkedin": ("Comp",), "meta": ("Sub", "Comp")}
    assert _keys(result)["apify_linkedin_ad"].units == 20
    assert _keys(result)["claude_profile"].units == 3  # synthesis still profiles every brand
    with pytest.raises(TypeError):
        result.brands_without_ids["x"] = ()  # type: ignore[index]


def test_channel_with_no_ids_has_no_collection_line():
    ws = _ws(channels=["meta"], sampling={"meta": {"full_per_brand": 10}},
             brands=[{"name": "Sub", "role": "subject"}, {"name": "Comp", "role": "competitor"}])
    result = estimate(ws, "full")
    assert result.ads_by_channel == {"meta": 0}
    assert not [i for i in result.items if i.stage == "collect"]
    assert all(i.units > 0 for i in result.items)


def test_acme_full_estimate_matches_hand_calculation():
    # Regions [US, UK] -> region units US + EU. IDs: Acme (li, meta, google, chatgpt), Globex (li, meta,
    # chatgpt), Initech (li, google, chatgpt). ChatGPT counts only brands with a chatgpt ID (all three).
    # (Before T5 every brand counted on every channel and regions were ignored: 765 ads.)
    # linkedin: 3 brands x 100                    = 300 ads -> apify_linkedin_ad 300 x 0.005   = 1.500
    # meta US:  2 brands x 30 assumed ("all")      =  60 ads -> apify_meta_ad      60 x 0.00075 = 0.045
    # meta EU:  2 brands x 30 assumed              =  60 ads -> meta_api_ad        60 x 0       = 0
    # google:   2 brands x 100 x 2 units           = 400 ads -> serpapi 2 x ceil(100/50) x 2 = 8 calls x 0.015 = 0.120
    # chatgpt:  3 brands x 25                      =  75 ads -> captured by hand, no collection cost = 0
    # vision:   300 x 1.3 + 120 x 1.3 + 400 x 0.65 + 75 x 1 = 390 + 156 + 260 + 75 = 881 images x 0.002 = 1.762
    # pages:    820 ads x 0.3 + 75 ads x 1         = 246 + 75 = 321 pages x 0.002          = 0.642
    # jev:      895 x 7 x 900                      = 5,638,500 tokens x 0.042e-6           = 0.236817
    # synth:    3 profiles x 0.10                                                          = 0.300
    # total 1.500 + 0.045 + 0.120 + 1.762 + 0.642 + 0.236817 + 0.300 = 4.605817; gated x 1.25 = 5.75727125
    result = estimate(_acme(), "full")
    assert dict(result.ads_by_channel) == {"linkedin": 300, "meta": 120, "google": 400, "chatgpt": 75}
    assert {k: i.units for k, i in _keys(result).items()} == {
        "apify_linkedin_ad": 300,
        "apify_meta_ad": 60,
        "meta_api_ad": 60,
        "serpapi_call": 8,
        "vision_image": 881,
        "firecrawl_page": 321,
        "jev_input_token": 5_638_500,
        "claude_profile": 3,
    }
    assert result.total_usd == pytest.approx(4.605817)
    assert result.gated_total_usd == pytest.approx(5.75727125)
    assert result.brands_without_ids == {
        "meta": ("Initech Intel",),
        "google": ("Globex Leads",),
    }
    assert result.uncapped == ()


def test_eu_and_uk_assumptions_are_listed_when_relevant():
    google = _ws(channels=["google"], regions=["US", "DE"], sampling={"google": {"full_per_brand": 10}})
    used = estimate(google, "full").assumptions_used
    assert "Google EU counted as one region unit" in used
    assert "UK Meta ads assumed covered by the Meta Ad Library API (verify)" not in used
    meta_uk = _ws(channels=["meta"], regions=["UK"], sampling={"meta": {"full_per_brand": 10}})
    used = estimate(meta_uk, "full").assumptions_used
    assert "UK Meta ads assumed covered by the Meta Ad Library API (verify)" in used
    assert "Google EU counted as one region unit" not in used
    us_only = _ws(channels=["google", "meta"], sampling={"google": {"full_per_brand": 10}, "meta": {"full_per_brand": 10}})
    used = estimate(us_only, "full").assumptions_used
    assert "Google EU counted as one region unit" not in used
    assert "UK Meta ads assumed covered by the Meta Ad Library API (verify)" not in used
