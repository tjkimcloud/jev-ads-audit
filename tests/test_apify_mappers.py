"""Each Apify mapper on its fictional fixture (same structure as the actor's documented example)."""

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from adsaudit.config.schema import Brand, PlatformId
from adsaudit.sources.apify_actor import MapError, Unsupported
from adsaudit.sources.apify_google import GoogleMapper
from adsaudit.sources.apify_linkedin import LinkedInMapper
from adsaudit.sources.apify_meta import MetaMapper
from adsaudit.sources.base import Sampling, build_record

FIX = Path(__file__).parent / "fixtures" / "apify"
AT = datetime(2026, 10, 20, tzinfo=UTC)
BRAND = Brand(name="Globex Leads", role="competitor")


def items(name):
    return json.loads((FIX / f"{name}_items.json").read_text())


def mapped(mapper, item, pid, country=None):
    record = mapper.to_record(item, pid, BRAND, country)
    extra = record.pop("_unmapped")
    return build_record(record, source="apify", adapter_version=mapper.adapter_version, collected_at=AT,
                        filters={"unmapped": extra}), extra


# --- LinkedIn ----------------------------------------------------------------------------------

LI = PlatformId(id="100200300", kind="page", verified=True)


def test_linkedin_video_maps_every_documented_field():
    ad, extra = mapped(LinkedInMapper(), items("linkedin")[0], LI)
    assert (ad.platform, ad.library_id, ad.format) == ("linkedin", "7100000001", "video")
    assert ad.library_url == "https://example.invalid/ad-library/detail/7100000001"
    assert (ad.advertiser.name, ad.advertiser.platform_id, ad.advertiser.kind) == ("Globex Leads", "100200300", "page")
    assert (ad.first_seen, ad.last_seen, ad.still_active) == (date(2026, 7, 1), date(2026, 7, 25), True)
    assert ad.paid_by == "Globex Leads, Inc." and ad.regions == []
    assert not ad.flags.thought_leader and not ad.flags.lead_form
    v = ad.variants[0]
    assert v.body == "Globex Leads re-checks every direct dial weekly.\nYour reps talk to buyers, not voicemail."
    assert (v.headline, v.cta_text) == ("Stop dialing dead numbers.", "Learn more")
    assert v.destination_url == "https://example.invalid/globex/dialer?utm_source=linkedin"
    assert [(a.kind, a.position, a.source_url) for a in v.assets] == [
        ("video", 0, "https://example.invalid/globex/video.mp4"),
        ("image", 1, "https://example.invalid/globex/video-poster.jpg"),
        ("logo", 2, "https://example.invalid/globex/logo.png"),
    ]
    # Unused fields are kept (scalars as is, lists and objects summarised), never silently lost.
    assert extra["totalImpressionsRaw"] == "5k-10k" and extra["daysRunning"] == 25
    assert extra["impressionsByCountry"] == "<list of 1>" and extra["targeting"] == "<list of 1>"
    assert "body" not in extra and "headline" not in extra


def test_linkedin_formats_and_assets():
    li = items("linkedin")
    image, _ = mapped(LinkedInMapper(), li[1], LI)
    assert image.format == "image" and image.still_active is False
    assert [a.kind for a in image.variants[0].assets] == ["image"]
    carousel, _ = mapped(LinkedInMapper(), li[2], LI)
    assert carousel.format == "carousel"
    assert [(a.kind, a.position) for a in carousel.variants[0].assets] == [("carousel_card", i) for i in range(3)]
    assert carousel.variants[0].cta_text is None
    doc, extra = mapped(LinkedInMapper(), li[3], LI)
    assert doc.format == "document" and [a.kind for a in doc.variants[0].assets] == ["document_page"]
    assert extra["documentUrl"] == "https://example.invalid/globex/benchmark.pdf"


def test_linkedin_thought_leader_ad_is_flagged_and_kept():
    ad, _ = mapped(LinkedInMapper(), items("linkedin")[4], LI)
    assert ad.flags.thought_leader and ad.advertiser.kind == "member"
    assert ad.advertiser.platform_id == "100200300"  # tied to the company it was requested for


def test_linkedin_carousel_cards_with_their_own_titles_and_links():
    item = dict(items("linkedin")[2], cards=[
        {"imageUrl": "https://example.invalid/c1.jpg", "title": "Find buyers", "clickUrl": "https://example.invalid/find"},
        {"imageUrl": "https://example.invalid/c2.jpg", "title": "Verify", "clickUrl": "https://example.invalid/verify"},
    ])
    ad, _ = mapped(LinkedInMapper(), item, LI)
    cards = ad.variants[0].assets
    assert [(c.headline, c.destination_url) for c in cards] == [
        ("Find buyers", "https://example.invalid/find"), ("Verify", "https://example.invalid/verify")]


def test_linkedin_message_ad_keeps_the_sender():
    item = dict(items("linkedin")[1], format="MESSAGE", sender="Pat Example")
    ad, _ = mapped(LinkedInMapper(), item, LI)
    assert ad.format == "message" and ad.variants[0].sender == "Pat Example"


@pytest.mark.parametrize("index, reason", [(5, "advertiserUrl"), (6, "adId: missing"), (7, "format: unknown value")])
def test_linkedin_malformed_items_raise_map_errors(index, reason):
    with pytest.raises(MapError, match=reason):
        LinkedInMapper().to_record(items("linkedin")[index], LI, BRAND, None)


def test_linkedin_input_uses_the_company_id_and_lookback():
    run_input = LinkedInMapper(today=date(2026, 10, 20)).build_input(LI, None, Sampling(15, 12), 15)
    assert run_input["startUrls"] == ["https://www.linkedin.com/ad-library/search?companyIds=100200300"]
    assert (run_input["maxItems"], run_input["maxItemsPerSearch"]) == (15, 15)
    assert (run_input["startDate"], run_input["endDate"]) == ("2025-10-20", "2026-10-20")
    with_country = LinkedInMapper(today=date(2026, 10, 20)).build_input(LI, "US", Sampling(5), 5)
    assert with_country["countries"] == ["US"] and "startDate" not in with_country
    with pytest.raises(Unsupported, match="numeric company ID"):
        LinkedInMapper().build_input(PlatformId(id="globex-leads", kind="page", verified=True), None, Sampling(5), 5)


# --- Meta --------------------------------------------------------------------------------------

META = PlatformId(id="100000000000002", kind="page", verified=True)


def test_meta_dco_ad_becomes_one_variant_per_version():
    ad, extra = mapped(MetaMapper(), items("meta")[0], META, "US")
    assert (ad.library_id, ad.format, ad.regions) == ("8100000001", "image", ["US"])
    assert ad.library_url == "https://www.facebook.com/ads/library/?id=8100000001"
    assert (ad.first_seen, ad.last_seen, ad.still_active) == (date(2026, 9, 1), date(2026, 10, 20), True)
    assert len(ad.variants) == 2
    v1, v2 = ad.variants
    assert v1.body == "Version 1: verified emails, no credit limits." and v1.headline == "Headline 1"
    assert (v1.description, v1.cta_text, v1.display_url) == ("Start free", "Sign up", "globex.example.invalid")
    assert v1.destination_url == "https://example.invalid/globex/v1" and v2.destination_url == "https://example.invalid/globex/v2"
    assert [a.source_url for a in v2.assets] == ["https://example.invalid/globex/meta-v2.jpg"]
    assert extra["placements"] == ["facebook", "instagram"] and extra["collation_count"] == 2
    assert extra["display_format"] == "DCO"


def test_meta_placeholders_never_become_copy():
    ad, _ = mapped(MetaMapper(), items("meta")[0], META, "US")
    for v in ad.variants:
        assert "{{" not in json.dumps(v.model_dump())


def test_meta_video_image_and_carousel():
    meta = items("meta")
    video, extra = mapped(MetaMapper(), meta[1], META, "US")
    assert video.format == "video" and video.variants[0].body == "See how Globex finds buyers.\nWatch the demo."
    assert [(a.kind, a.source_url) for a in video.variants[0].assets] == [
        ("video", "https://example.invalid/globex/meta-video-hd.mp4"),
        ("image", "https://example.invalid/globex/meta-video-preview.jpg"),
    ]
    assert extra["placements"] == ["facebook", "instagram", "threads"]
    image, _ = mapped(MetaMapper(), meta[2], META, "GB")
    assert image.format == "image" and image.still_active is False and image.flags.partnership
    assert image.variants[0].headline == "Try Globex Leads free" and image.regions == ["GB"]
    carousel, _ = mapped(MetaMapper(), meta[3], META, "US")
    cards = carousel.variants[0].assets
    assert carousel.format == "carousel" and [c.kind for c in cards] == ["carousel_card", "carousel_card"]
    assert [(c.headline, c.destination_url) for c in cards] == [
        ("Find buyers", "https://example.invalid/globex/find"), ("Verify emails", "https://example.invalid/globex/verify")]


@pytest.mark.parametrize("index, reason", [(4, "pageID"), (5, "adArchiveID: missing")])
def test_meta_malformed_items_raise_map_errors(index, reason):
    with pytest.raises(MapError, match=reason):
        MetaMapper().to_record(items("meta")[index], META, BRAND, "US")


def test_meta_input_is_an_active_ads_library_url_per_country():
    run_input = MetaMapper().build_input(META, "US", Sampling(37), 37)
    url = run_input["startUrls"][0]["url"]
    assert url.startswith("https://www.facebook.com/ads/library/?")
    assert "view_all_page_id=100000000000002" in url and "country=US" in url and "active_status=active" in url
    assert run_input["resultsLimit"] == 37
    with pytest.raises(Unsupported):
        MetaMapper().build_input(META, "EU", Sampling(5), 5)
    with pytest.raises(Unsupported):
        MetaMapper().build_input(PlatformId(id="globexleads", kind="instagram", verified=True), "US", Sampling(5), 5)


# --- Google ------------------------------------------------------------------------------------

GOOGLE = PlatformId(id="AR00000000000000000002", kind="legal_entity", verified=True)


def test_google_image_ad_maps_variations_regions_and_surfaces():
    ad, extra = mapped(GoogleMapper(), items("google")[0], GOOGLE, "US")
    assert (ad.library_id, ad.format, ad.sub_platform) == ("CR00000000000000000001", "display", "youtube,search")
    assert ad.library_url == "https://example.invalid/advertiser/AR00000000000000000002/creative/CR00000000000000000001"
    assert ad.advertiser.name == "Globex Leads LLC" and ad.regions == ["US"]
    assert (ad.first_seen, ad.last_seen, ad.still_active) == (date(2026, 7, 4), date(2026, 10, 17), None)
    assert len(ad.variants) == 2
    v = ad.variants[0]
    assert (v.description, v.cta_text, v.destination_url) == (
        "Verified contact data, no credit limits.", "SIGN UP", "https://example.invalid/globex/trial")
    assert [(a.kind, a.source_url) for a in v.assets] == [("image", "https://example.invalid/globex/g-1.png")]
    assert extra["numServedDays"] == 105 and extra["preview_url"] == "https://example.invalid/globex/g-preview-1"
    assert extra["targeting"] == "<dict of 1>"


def test_google_text_ad_is_a_search_ad_and_a_list_of_headlines_stays_a_list():
    google = items("google")
    text_ad, _ = mapped(GoogleMapper(), google[1], GOOGLE, "US")
    assert text_ad.format == "search" and text_ad.sub_platform == "search"
    assert text_ad.variants[0].headline == "Globex Leads | Contact Data"
    listed = dict(google[1], variations=[dict(google[1]["variations"][0], headline=None,
                                               headlines=["Globex | Leads", "Free Trial"])])
    ad, _ = mapped(GoogleMapper(), listed, GOOGLE, "US")
    assert ad.variants[0].headlines == ["Globex | Leads", "Free Trial"] and ad.variants[0].headline is None


def test_google_video_and_no_variations():
    google = items("google")
    video, _ = mapped(GoogleMapper(), google[2], GOOGLE, "US")
    assert video.format == "youtube" and video.regions == ["US", "GB"]
    assert [a.kind for a in video.variants[0].assets] == ["video", "image"]
    bare, _ = mapped(GoogleMapper(), google[3], GOOGLE, "US")
    assert [a.source_url for a in bare.variants[0].assets] == ["https://example.invalid/globex/g-preview-1"]


@pytest.mark.parametrize("index, reason", [(4, "advertiserId"), (5, "creativeId: missing")])
def test_google_malformed_items_raise_map_errors(index, reason):
    with pytest.raises(MapError, match=reason):
        GoogleMapper().to_record(items("google")[index], GOOGLE, BRAND, "US")


def test_google_input_is_the_advertiser_url_per_region():
    run_input = GoogleMapper().build_input(GOOGLE, "GB", Sampling(15), 15)
    assert run_input["startUrls"] == [{"url": "https://adstransparency.google.com/advertiser/AR00000000000000000002?region=GB"}]
    assert run_input["resultsLimit"] == 15 and run_input["ocr"] is False
    with pytest.raises(Unsupported):
        GoogleMapper().build_input(PlatformId(id="Globex", kind="display_name", verified=True), "US", Sampling(5), 5)
