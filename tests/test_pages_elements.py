"""page and match elements once landing pages are fetched: payloads, skip reasons, currency."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.elements.extract import PageIn
from adsaudit.ops.manifest import start_run
from adsaudit.packs import build_requests, load_packs
from adsaudit.pages.fetch import FetchResult
from adsaudit.stages.elements import build_elements
from adsaudit.stages.normalize import normalize
from adsaudit.stages.pages import fetch_pages
from tests.page_fakes import FakeFetcher, simple_html
from tests.test_elements_extract import by_name, unit

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"

PAGE = PageIn(
    status="ok",
    title="Verified direct dials | Acme Data",
    h1="Direct dials that actually connect",
    hero_text="Acme Data verifies every mobile number before your reps dial. Start free trial",
    ctas=("Start free trial", "Book a demo"),
    forms=({"fields": 3}, {"fields": "unknown", "provider": "hubspot"}),
    proof_blocks=({"kind": "stat", "text": "98% direct-dial accuracy"}, {"kind": "logos", "text": "Trusted by 2,000+ teams"}),
    pricing_present=True,
    lines=(
        "Direct dials that actually connect",
        "Acme Data verifies every mobile number before your reps dial. Start free trial",
        "Our careers page is hiring engineers",
        "98% direct-dial accuracy, checked every 30 days.",
        "Reps book three times more meetings with verified mobile numbers.",
        "Connect rates rise 40 percent in the first quarter.",
    ),
)

AD = dict(
    body="Stop wasting calls on dead numbers. Verified mobile numbers with 98% accuracy and 40% more connects.",
    headline="Verified direct dials", cta_text="Start free trial",
)


def test_page_payload_is_the_extracted_blocks():
    page = by_name(unit(page=PAGE, **AD))["page"]
    assert page.skipped_reason is None and page.extraction_method == "page_blocks"
    assert page.payload == {
        "title": "Verified direct dials | Acme Data",
        "h1": "Direct dials that actually connect",
        "hero": "Acme Data verifies every mobile number before your reps dial. Start free trial",
        "ctas": ["Start free trial", "Book a demo"],
        "forms": ["form with 3 fields", "embedded hubspot form, fields unknown"],
        "proof": ["stat: 98% direct-dial accuracy", "logos: Trusted by 2,000+ teams"],
        "pricing_shown": True,
    }
    assert "first_screen" not in page.payload  # no rendered first screen with the http fetcher


def test_match_payload_pairs_the_ad_with_page_hero_ctas_and_relevant_lines():
    match = by_name(unit(page=PAGE, **AD))["match"]
    assert match.skipped_reason is None and match.extraction_method == "ad_vs_page_blocks"
    p = match.payload
    assert p["ad_offer"] == {"headline": "Verified direct dials", "cta": "Start free trial"}
    assert p["ad_promise"]["text"].startswith("Stop wasting calls")
    assert p["page_h1"] == PAGE.h1 and p["page_hero"] == PAGE.hero_text and p["page_ctas"] == list(PAGE.ctas)
    # "98%" is on the page verbatim: code settles it, Jev only sees the reworded one.
    assert p["ad_stats"] == ["40%"]
    assert match.facts == {"ad_stats": ["98%", "40%"], "ad_stats_exact_on_page": ["98%"]}
    assert "Our careers page is hiring engineers" not in p["relevant_lines"]
    assert "Connect rates rise 40 percent in the first quarter." in p["relevant_lines"]
    assert "Reps book three times more meetings with verified mobile numbers." in p["relevant_lines"]
    assert PAGE.h1 not in p["relevant_lines"] and PAGE.hero_text not in p["relevant_lines"]


def test_all_ad_stats_found_verbatim_means_no_stat_question():
    ad = dict(AD, body="Verified mobile numbers with 98% accuracy.")
    match = by_name(unit(page=PAGE, **ad))["match"]
    assert "ad_stats" not in match.payload
    resolved = load_packs(["core"])
    asked = resolved.questions_for("match", match.payload, match.facts)
    assert "claimed_stat_on_page" not in asked and "visual_continuity" not in asked
    assert {"hero_restates_promise", "offer_visible_first_screen", "cta_consistent"} <= set(asked)
    with_stat = by_name(unit(page=PAGE, **AD))["match"]
    assert "claimed_stat_on_page" in resolved.questions_for("match", with_stat.payload, with_stat.facts)


@pytest.mark.parametrize("status", ["blocked", "gated", "404", "error", "none"])
def test_non_ok_page_makes_page_and_match_unassessable(status):
    out = by_name(unit(page=PageIn(status=status), **AD))
    assert out["page"].skipped_reason == out["match"].skipped_reason == f"page_status_{status}"
    assert out["page"].payload is None and out["match"].payload is None


def test_without_a_fetched_page_the_old_reasons_hold():
    out = by_name(unit(**AD))
    assert out["page"].skipped_reason == "no_landing_page_fetched"
    assert by_name(unit(destination_url=None, **AD))["match"].skipped_reason == "no_destination_url"


def test_match_needs_ad_text():
    out = by_name(unit(page=PAGE, body=None, headline=None, cta_text=None, assets=()))
    assert out["page"].skipped_reason is None
    assert out["match"].skipped_reason == "no_ad_text"


def test_payloads_stay_small():
    long_page = replace(PAGE, lines=tuple(f"Verified mobile numbers line {i} " + "word " * 80 for i in range(200)))
    match = by_name(unit(page=long_page, **AD))["match"]
    assert len(match.payload["relevant_lines"]) <= 6
    assert all(len(line) <= 200 for line in match.payload["relevant_lines"])
    assert len(json.dumps(match.payload)) < 2500


# --- stage: elements reads the pages stage's links -------------------------------------------


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {"stages": ["normalize", "pages", "elements"]})
        normalize(conn, ws, ACME / "raw", run_id, ws_root=root)
        yield ws, root, conn, run_id


def _el(conn, unit_id, element):
    return conn.execute("SELECT * FROM elements WHERE unit_id = ? AND element = ?", (unit_id, element)).fetchone()


def _unit_with(conn, where: str) -> str:
    return conn.execute(
        f"SELECT v.variant_id FROM current_variants v JOIN ads a ON a.record_id = v.record_id WHERE {where} "
        "ORDER BY v.variant_id LIMIT 1"
    ).fetchone()[0]


def test_stage_emits_page_and_match_for_ok_pages_and_reasons_for_the_rest(setup):
    ws, root, conn, run_id = setup
    blocked_unit = _unit_with(conn, "a.is_lead_form = 0 AND v.destination_url_clean IS NOT NULL")
    blocked_url = conn.execute("SELECT destination_url_clean FROM variants WHERE variant_id = ?", (blocked_unit,)).fetchone()[0]
    lead_unit = _unit_with(conn, "a.is_lead_form = 1")
    fetch_pages(conn, ws, run_id, FakeFetcher({blocked_url: FetchResult(
        "blocked", blocked_url, 403, (), None, False, "acme-data.example: HTTP 403", "marked_missing")}))
    build_elements(conn, ws, run_id, ws_root=root)

    assert _el(conn, blocked_unit, "page")["skipped_reason"] == "page_status_blocked"
    assert _el(conn, blocked_unit, "match")["skipped_reason"] == "page_status_blocked"
    assert _el(conn, lead_unit, "match")["skipped_reason"] == "page_status_none"
    ok_unit = _unit_with(conn, f"a.is_lead_form = 0 AND v.destination_url_clean IS NOT NULL "
                               f"AND v.destination_url_clean != '{blocked_url}'")
    page, match = _el(conn, ok_unit, "page"), _el(conn, ok_unit, "match")
    assert page["skipped_reason"] is None and json.loads(page["payload"])["h1"] == "Verified contact data"
    assert match["skipped_reason"] is None and match["payload_sha256"]
    resolved = load_packs(["core"])
    assert [r.element for r in build_requests(match, resolved)] == ["match"]
    assert [r.element for r in build_requests(page, resolved)] == ["page"]


def test_unchanged_page_in_a_new_run_keeps_payload_hashes(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    build_elements(conn, ws, run_id, ws_root=root)
    before = {(r["unit_id"], r["element"]): r["payload_sha256"]
              for r in conn.execute("SELECT * FROM elements WHERE element IN ('page', 'match')")}

    run2 = start_run(conn, ws.name, "competitor", {"stages": ["pages", "elements"]})
    fetch_pages(conn, ws, run2, FakeFetcher())
    report = build_elements(conn, ws, run2, ws_root=root)
    after = {(r["unit_id"], r["element"]): r["payload_sha256"]
             for r in conn.execute("SELECT * FROM elements WHERE element IN ('page', 'match')")}
    assert after == before and report.updated == 0  # nothing new for judge

    run3 = start_run(conn, ws.name, "competitor", {"stages": ["pages", "elements"]})
    fetch_pages(conn, ws, run3, FakeFetcher(default=simple_html("Fresh headline", "Fresh copy for every rep.")))
    report = build_elements(conn, ws, run3, ws_root=root)
    assert report.updated > 0


def test_a_stale_link_to_an_old_destination_is_ignored(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    vid = _unit_with(conn, "a.is_lead_form = 0 AND a.format = 'image' AND v.destination_url_clean IS NOT NULL")
    conn.execute("UPDATE variants SET destination_url_clean = 'https://www.acme-data.example/new-page' "
                 "WHERE variant_id = ?", (vid,))
    build_elements(conn, ws, run_id, ws_root=root)
    assert _el(conn, vid, "page")["skipped_reason"] == "no_landing_page_fetched"
