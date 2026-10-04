import json
import unicodedata
from datetime import date

import pytest
from pydantic import ValidationError

from adsaudit.records import RawAd, RawAsset, RawVariant, load_raw_ads


def _ad(**over):
    data = {
        "platform": "linkedin",
        "library_id": "900001",
        "sub_platform": "feed",
        "advertiser": {"name": "Acme Data", "platform_id": "acme-data", "kind": "page"},
        "library_url": "https://www.linkedin.com/ad-library/detail/900001",
        "format": "image",
        "regions": ["US"],
        "first_seen": "2026-08-01",
        "last_seen": "2026-09-30",
        "still_active": True,
        "variants": [{"body": "Stop paying per record.", "assets": [{"kind": "image", "position": 0}]}],
        "provenance": {"source": "synthetic", "adapter_version": "1", "collected_at": "2026-10-01T00:00:00Z"},
    }
    data.update(over)
    return data


def _locs(exc: ValidationError):
    return [err["loc"] for err in exc.errors()]


def test_valid_record_round_trips():
    ad = RawAd.model_validate(_ad())
    assert ad.record_id == "linkedin:900001"
    assert ad.first_seen == date(2026, 8, 1)
    assert ad.flags.lead_form is False
    again = RawAd.model_validate_json(ad.model_dump_json())
    assert again == ad


@pytest.mark.parametrize(
    "where",
    [
        lambda d: d.update(extra_field=1),
        lambda d: d["advertiser"].update(extra=1),
        lambda d: d["variants"][0].update(extra=1),
        lambda d: d["variants"][0]["assets"][0].update(extra=1),
        lambda d: d["provenance"].update(extra=1),
        lambda d: d.update(flags={"thought_leader": True, "boosted": True}),
    ],
)
def test_rejects_extra_fields(where):
    data = _ad()
    where(data)
    with pytest.raises(ValidationError):
        RawAd.model_validate(data)


def test_rejects_zero_variants():
    with pytest.raises(ValidationError) as e:
        RawAd.model_validate(_ad(variants=[]))
    assert ("variants",) in _locs(e.value)


def test_control_character_error_names_the_field():
    data = _ad()
    data["variants"][0]["headline"] = "Clean\x00data"
    with pytest.raises(ValidationError) as e:
        RawAd.model_validate(data)
    assert ("variants", 0, "headline") in _locs(e.value)
    assert "control character" in str(e.value)


@pytest.mark.parametrize("bad", ["\x1b[31mred", "a\rb", "bell\x07", "del\x7f", "c1\x85"])
def test_control_characters_rejected(bad):
    with pytest.raises(ValidationError):
        RawVariant.model_validate({"body": bad})


def test_newline_and_tab_allowed():
    v = RawVariant.model_validate({"body": "line one\n\tline two"})
    assert v.body == "line one\n\tline two"


def test_nfc_normalization_and_strip():
    decomposed = unicodedata.normalize("NFD", "  Données fiables  ")
    assert decomposed != unicodedata.normalize("NFC", decomposed)
    v = RawVariant.model_validate({"body": decomposed})
    assert v.body == "Données fiables"
    assert unicodedata.is_normalized("NFC", v.body)


def test_empty_strings_become_none():
    v = RawVariant.model_validate({"body": "   ", "headline": "", "cta_text": "Learn more"})
    assert v.body is None and v.headline is None and v.cta_text == "Learn more"


def test_required_strings_cannot_be_empty():
    with pytest.raises(ValidationError) as e:
        RawAd.model_validate(_ad(library_id="  "))
    assert ("library_id",) in _locs(e.value)


def test_nested_strings_are_cleaned():
    data = _ad(regions=[" US ", "UK"])
    data["advertiser"]["name"] = "  Acme Data "
    ad = RawAd.model_validate(data)
    assert ad.regions == ["US", "UK"]
    assert ad.advertiser.name == "Acme Data"
    data["regions"] = ["US\x00"]
    with pytest.raises(ValidationError) as e:
        RawAd.model_validate(data)
    assert ("regions", 0) in _locs(e.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("platform", "tiktok"),
        ("format", "hologram"),
        ("first_seen", "yesterday"),
        ("still_active", "maybe"),
    ],
)
def test_enumerations_and_types(field, value):
    with pytest.raises(ValidationError) as e:
        RawAd.model_validate(_ad(**{field: value}))
    assert (field,) in _locs(e.value)


def test_asset_kinds_and_numbers():
    RawAsset.model_validate({"kind": "carousel_card", "position": 2, "width": 1080, "height": 1080})
    for bad in ({"kind": "gif", "position": 0}, {"kind": "image", "position": -1},
                {"kind": "image", "position": 0, "width": 0}, {"kind": "video", "position": 0, "duration_s": -3}):
        with pytest.raises(ValidationError):
            RawAsset.model_validate(bad)


def test_provenance_source_enumerated():
    data = _ad()
    data["provenance"]["source"] = "spreadsheet"
    with pytest.raises(ValidationError):
        RawAd.model_validate(data)


def test_load_raw_ads_accepts_one_or_a_list(tmp_path):
    one = tmp_path / "one.json"
    one.write_text(json.dumps(_ad()))
    many = tmp_path / "many.json"
    many.write_text(json.dumps([_ad(), _ad(library_id="900002")]))
    assert [a.library_id for a in load_raw_ads(one)] == ["900001"]
    assert [a.library_id for a in load_raw_ads(many)] == ["900001", "900002"]


def test_load_raw_ads_list_error_locations_include_the_index(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps([_ad(), _ad(format="hologram")]))
    with pytest.raises(ValidationError) as e:
        load_raw_ads(path)
    assert (1, "format") in _locs(e.value)


@pytest.mark.parametrize("good", ["900001", "CR00000000000000000001", "obs-0001", "a.b_c-d", "A" * 128])
def test_library_id_accepts_safe_ids(good):
    assert RawAd.model_validate(_ad(library_id=good)).library_id == good


@pytest.mark.parametrize("bad", ["a/b", "a\\b", "a#b", "a:b", "a..b", "..", ".hidden", "-x", "_x", "a b", "A" * 129, "é1"])
def test_library_id_rejects_unsafe_ids(bad):
    with pytest.raises(ValidationError) as e:
        RawAd.model_validate(_ad(library_id=bad))
    assert ("library_id",) in _locs(e.value)


def test_duplicate_json_keys_rejected_naming_the_key(tmp_path):
    from adsaudit.records import RawRecordError

    path = tmp_path / "dup.json"
    text = json.dumps(_ad())
    path.write_text(text[:-1] + ', "format": "video"}')
    with pytest.raises(RawRecordError, match="'format'"):
        load_raw_ads(path)
    nested = json.dumps(_ad()).replace('"name": "Acme Data"', '"name": "Acme Data", "name": "Other"')
    path.write_text(nested)
    with pytest.raises(RawRecordError, match="'name'"):
        load_raw_ads(path)


@pytest.mark.parametrize("text", ["{not json", '{"a": NaN}', "[1, 2"])
def test_malformed_json_is_a_raw_record_error(tmp_path, text):
    from adsaudit.records import RawRecordError

    path = tmp_path / "bad.json"
    path.write_text(text)
    with pytest.raises(RawRecordError):
        load_raw_ads(path)


def test_carousel_cards_carry_headline_and_destination():
    asset = RawAsset.model_validate(
        {"kind": "carousel_card", "position": 0, "headline": " Card one ", "destination_url": "https://acme.example/1"}
    )
    assert asset.headline == "Card one" and asset.destination_url == "https://acme.example/1"


def test_raw_bytes_must_be_utf8_bom_allowed():
    from adsaudit.records import RawRecordError, parse_raw_ads

    text = json.dumps(_ad(), ensure_ascii=False).encode("utf-8")
    assert parse_raw_ads(b"\xef\xbb\xbf" + text)[0].library_id == "900001"
    with pytest.raises(RawRecordError, match="not UTF-8 text"):
        parse_raw_ads(json.dumps(_ad()).replace("Acme Data", "Acm\xe9 Data").encode("latin-1"))
    with pytest.raises(RawRecordError, match="not UTF-8 text"):
        parse_raw_ads(json.dumps(_ad()).encode("utf-16"))
