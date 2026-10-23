import json
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from adsaudit.records import RawAd
from adsaudit.sources.base import (
    CanaryHalt,
    build_record,
    check_canary,
    clean_text,
    clean_tree,
    empty_rates,
    load_previous_rates,
    write_collect_log,
)

AT = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def test_clean_text_normalises_line_breaks_and_drops_other_controls():
    assert clean_text("a\r\nb\rc\nd\te") == "a\nb\nc\nd\te"
    assert clean_text("x\x0by\x0cz") == "x\ny\nz"  # vertical tab and form feed are line breaks
    assert clean_text("bell\x07 null\x00 del\x7f c1\x85") == "bell null del c1"


def test_clean_tree_cleans_nested_strings_only():
    data = {"a": ["x\r\ny", {"b": "z\r"}], "n": 3, "t": True, "none": None}
    assert clean_tree(data) == {"a": ["x\ny", {"b": "z\n"}], "n": 3, "t": True, "none": None}


def _record(**over):
    record = {
        "platform": "meta", "library_id": "123", "advertiser": {"name": "Globex Leads", "platform_id": "100"},
        "format": "image", "variants": [{"body": "Line one\r\nLine two"}],
    }
    record.update(over)
    return record


def test_build_record_fills_provenance_and_cleans_text():
    ad = build_record(_record(), source="apify", adapter_version="apify_meta/1", collected_at=AT,
                      filters={"actor": "x/y", "country": "US"})
    assert isinstance(ad, RawAd)
    assert ad.variants[0].body == "Line one\nLine two"
    assert ad.provenance.source == "apify" and ad.provenance.adapter_version == "apify_meta/1"
    assert ad.provenance.collected_at == AT and ad.provenance.filters == {"actor": "x/y", "country": "US"}


def test_build_record_raises_validation_error_for_a_bad_item():
    with pytest.raises(ValidationError):
        build_record(_record(format="hologram"), source="apify", adapter_version="v", collected_at=AT)


def _ad(lid, body="b", headline=None, url=None, assets=(), first_seen=None, platform="meta"):
    return build_record(
        _record(platform=platform, library_id=lid, first_seen=first_seen,
                variants=[{"body": body, "headline": headline, "destination_url": url,
                           "assets": [{"kind": "image", "position": i, "source_url": a} for i, a in enumerate(assets)]}]),
        source="apify", adapter_version="v", collected_at=AT,
    )


def test_empty_rates_per_platform():
    ads = [_ad("1", headline="h", url="https://x.example", assets=["https://x.example/i.png"]),
           _ad("2", body=None), _ad("3"), _ad("4", platform="linkedin")]
    rates = empty_rates(ads)
    assert rates["meta"]["n"] == 3
    assert rates["meta"]["empty"]["body"] == pytest.approx(1 / 3)
    assert rates["meta"]["empty"]["headline"] == pytest.approx(2 / 3)
    assert rates["meta"]["empty"]["media"] == pytest.approx(2 / 3)
    assert rates["meta"]["empty"]["first_seen"] == 1.0
    assert rates["linkedin"]["n"] == 1


def _rates(n, **empty):
    base = {"body": 0.0, "headline": 0.0, "cta_text": 0.0, "destination_url": 0.0, "media": 0.0, "first_seen": 0.0}
    base.update(empty)
    return {"meta": {"n": n, "empty": base}}


def test_canary_quiet_without_a_previous_run_or_small_samples():
    assert check_canary(_rates(10, body=1.0), None) == []
    assert check_canary(_rates(3, body=1.0), _rates(10)) == []  # too few ads this run to tell


def test_canary_warns_on_a_moderate_jump():
    warnings = check_canary(_rates(10, body=0.4), _rates(10, body=0.1))
    assert len(warnings) == 1 and "meta" in warnings[0] and "body" in warnings[0]
    assert "40%" in warnings[0] and "10%" in warnings[0]


def test_canary_halts_on_a_big_jump():
    with pytest.raises(CanaryHalt) as e:
        check_canary(_rates(10, destination_url=0.9), _rates(10, destination_url=0.1))
    assert "destination_url" in str(e.value) and "--ignore-canary" in str(e.value)


def test_canary_ignore_turns_a_halt_into_a_warning():
    warnings = check_canary(_rates(10, media=1.0), _rates(10), ignore=True)
    assert len(warnings) == 1 and "media" in warnings[0]


def test_previous_rates_come_from_the_latest_earlier_log_with_that_platform(tmp_path):
    write_collect_log(tmp_path, "20261001T000000000000Z-aaaaaa", _rates(10, body=0.1), [])
    write_collect_log(tmp_path, "20261008T000000000000Z-bbbbbb", {"linkedin": _rates(5)["meta"]}, [])
    write_collect_log(tmp_path, "20261015T000000000000Z-cccccc", _rates(10, body=0.2), [{"brand": "x"}])
    prev = load_previous_rates(tmp_path, before="20261015T000000000000Z-cccccc")
    assert prev["meta"]["empty"]["body"] == 0.1  # the 10-15 run itself is not "previous"
    assert prev["linkedin"]["n"] == 5
    log = json.loads((tmp_path / "20261015T000000000000Z-cccccc.json").read_text())
    assert log["counts"] == [{"brand": "x"}]
    assert load_previous_rates(tmp_path / "missing", before="z") is None
