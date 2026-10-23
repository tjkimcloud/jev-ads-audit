"""The pages stage end to end on the synthetic Acme ads, with a fake fetcher (no network)."""

from __future__ import annotations

import io
import json
import shutil
from pathlib import Path

import pytest

from adsaudit import cli
from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.ops.manifest import start_run
from adsaudit.pages.fetch import FetchResult
from adsaudit.stages import pages as pages_stage
from adsaudit.stages.normalize import normalize
from adsaudit.stages.pages import fetch_pages, page_id_for
from adsaudit.urls import clean_url
from tests.page_fakes import FakeFetcher, fixture_html, simple_html

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {"stages": ["normalize", "pages"]})
        normalize(conn, ws, ACME / "raw", run_id, ws_root=root)
        yield ws, root, conn, run_id


def _new_run(conn, ws):
    return start_run(conn, ws.name, "competitor", {"stages": ["pages"]})


def _expected_urls(conn) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT v.destination_url_clean AS url FROM current_variants v JOIN ads a ON a.record_id = v.record_id "
        "WHERE a.is_lead_form = 0 AND v.destination_url_clean IS NOT NULL"
    )
    cards = conn.execute(
        "SELECT s.card_destination_url AS url FROM current_assets s JOIN ads a ON a.record_id = s.record_id "
        "WHERE a.is_lead_form = 0 AND s.card_destination_url IS NOT NULL"
    )
    return sorted({r["url"] for r in rows} | {clean_url(r["url"]) for r in cards})


def _card_links(conn) -> int:
    """Carousel cards whose cleaned link differs from their variant's own link."""
    return sum(
        clean_url(r["card_destination_url"]) != r["destination_url_clean"]
        for r in conn.execute(
            "SELECT s.card_destination_url, v.destination_url_clean FROM current_assets s "
            "JOIN variants v ON v.variant_id = s.variant_id JOIN ads a ON a.record_id = s.record_id "
            "WHERE a.is_lead_form = 0 AND s.card_destination_url IS NOT NULL"
        )
    )


def _links(conn):
    return {(r["variant_id"], r["link_kind"], r["asset_id"]): r["page_id"] for r in conn.execute("SELECT * FROM ad_pages")}


def test_fetches_each_distinct_url_once_and_links_every_current_variant(setup):
    ws, root, conn, run_id = setup
    fetcher = FakeFetcher()
    report = fetch_pages(conn, ws, run_id, fetcher)
    expected = _expected_urls(conn)
    assert fetcher.calls == expected  # sorted, each once, tracking parameters already gone
    assert report.urls == report.fetched == report.ok == report.new == len(expected)
    assert all("utm_" not in u and "gclid" not in u for u in fetcher.calls)

    variants = conn.execute(
        "SELECT v.variant_id, v.destination_url_clean, a.is_lead_form FROM current_variants v "
        "JOIN ads a ON a.record_id = v.record_id"
    ).fetchall()
    links = _links(conn)
    for v in variants:
        if v["is_lead_form"]:
            assert links[(v["variant_id"], "lead_form", None)] is None
        elif v["destination_url_clean"]:
            page_id = links[(v["variant_id"], "destination", None)]
            assert page_id == page_id_for(run_id, v["destination_url_clean"])
            row = conn.execute("SELECT clean_url, status, fetcher FROM pages WHERE page_id = ?", (page_id,)).fetchone()
            assert (row["clean_url"], row["status"], row["fetcher"]) == (v["destination_url_clean"], "ok", "fake")
        else:
            assert links[(v["variant_id"], "none", None)] is None
    assert report.lead_form == sum(v["is_lead_form"] for v in variants) > 0
    assert report.links_written == len(links) == len(variants) + _card_links(conn)
    assert _card_links(conn) > 0  # the Acme set has carousels whose cards link to their own pages
    card = conn.execute("SELECT * FROM ad_pages WHERE asset_id IS NOT NULL ORDER BY asset_id LIMIT 1").fetchone()
    assert card["link_kind"] == "destination" and card["page_id"] is not None


def test_page_row_holds_the_extracted_blocks(setup):
    ws, root, conn, run_id = setup
    url = _expected_urls(conn)[0]
    fetch_pages(conn, ws, run_id, FakeFetcher({url: FetchResult(
        "ok", url, 200, ("https://www.acme-data.example/product",), fixture_html("acme_product.html"))}))
    row = conn.execute("SELECT * FROM pages WHERE clean_url = ?", (url,)).fetchone()
    assert row["h1"] == "Direct dials that actually connect"
    assert json.loads(row["ctas"]) == ["Book a demo", "Start free trial", "Get started"]
    assert json.loads(row["forms"]) == [{"fields": 3}]
    assert row["pricing_present"] == 1
    assert json.loads(row["tags_found"]) == ["linkedin_insight", "meta_pixel", "google_tag"]
    assert json.loads(row["redirect_chain"]) == ["https://www.acme-data.example/product"]
    assert row["http_status"] == 200 and row["content_hash"] and row["content_changed"] is None
    assert row["first_screen_desc"] is None and row["screenshot_path"] is None  # needs a rendering fetcher
    assert "98% direct-dial accuracy, checked every 30 days." in json.loads(row["lines"])


def test_rerun_in_the_same_run_fetches_nothing(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    before = _links(conn)
    again = FakeFetcher()
    report = fetch_pages(conn, ws, run_id, again)
    assert again.calls == [] and report.fetched == 0 and report.reused == report.urls
    assert report.links_written == 0 and _links(conn) == before


def test_next_run_records_unchanged_and_changed_content(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    urls = _expected_urls(conn)
    run2 = _new_run(conn, ws)
    changed_url = urls[0]
    report = fetch_pages(conn, ws, run2, FakeFetcher({changed_url: simple_html("A brand new headline", "New copy")}))
    assert report.changed == 1 and report.unchanged == len(urls) - 1 and report.new == 0
    rows = {r["clean_url"]: r["content_changed"] for r in conn.execute("SELECT * FROM pages WHERE run_id = ?", (run2,))}
    assert rows[changed_url] == 1 and all(v == 0 for u, v in rows.items() if u != changed_url)
    assert set(_links(conn).values()) - {None} == {page_id_for(run2, u) for u in urls}
    assert conn.execute("SELECT COUNT(*) FROM pages").fetchone()[0] == 2 * len(urls)  # history kept


def test_non_ok_pages_are_recorded_and_logged_with_the_host_only(setup):
    ws, root, conn, run_id = setup
    blocked, challenge = _expected_urls(conn)[:2]
    fetcher = FakeFetcher({
        blocked: FetchResult("blocked", blocked, 403, (), None, False, "globex-leads.example: HTTP 403", "marked_missing"),
        challenge: "<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>",
    })
    report = fetch_pages(conn, ws, run_id, fetcher)
    assert report.not_ok == {"blocked": 2}
    statuses = {r["clean_url"]: (r["status"], r["error"]) for r in conn.execute("SELECT * FROM pages")}
    assert statuses[blocked] == ("blocked", "globex-leads.example: HTTP 403")
    assert statuses[challenge] == ("blocked", "bot challenge page")
    failures = conn.execute("SELECT record, error, outcome FROM failures WHERE stage = 'pages' ORDER BY record").fetchall()
    assert sorted(f["record"] for f in failures) == sorted(page_id_for(run_id, u) for u in (blocked, challenge))
    assert all("/" not in f["error"] for f in failures)
    # A blocked page is still linked: elements reads its status to make match unassessable.
    assert page_id_for(run_id, blocked) in set(_links(conn).values())


def test_fetch_error_keeps_the_previous_page_linked(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    url = _expected_urls(conn)[0]
    run2 = _new_run(conn, ws)
    err = FetchResult("error", url, None, (), None, False, "acme-data.example: connection failed (OSError)", "skipped")
    fetch_pages(conn, ws, run2, FakeFetcher({url: err}))
    linked = {p for p in _links(conn).values() if p}
    assert page_id_for(run_id, url) in linked and page_id_for(run2, url) not in linked
    assert conn.execute("SELECT status FROM pages WHERE page_id = ?", (page_id_for(run2, url),)).fetchone()[0] == "error"


def test_a_fetcher_exception_is_contained(setup):
    ws, root, conn, run_id = setup
    url = _expected_urls(conn)[0]
    report = fetch_pages(conn, ws, run_id, FakeFetcher({url: RuntimeError(f"boom {url}")}))
    assert report.not_ok == {"error": 1} and report.ok == report.urls - 1
    failure = conn.execute("SELECT error, outcome FROM failures WHERE stage = 'pages'").fetchone()
    assert failure["error"] == "fetch failed (RuntimeError)" and failure["outcome"] == "skipped"


def test_limit_caps_fetches_and_the_rest_follow_later(setup):
    ws, root, conn, run_id = setup
    report = fetch_pages(conn, ws, run_id, FakeFetcher(), limit=2)
    assert report.fetched == 2 and report.not_fetched == report.urls - 2
    linked_pages = {p for p in _links(conn).values() if p}
    assert len(linked_pages) == 2
    rest = FakeFetcher()
    report = fetch_pages(conn, ws, run_id, rest)
    assert report.reused == 2 and len(rest.calls) == report.urls - 2


def test_carousel_card_links_are_cleaned_and_linked_per_card(setup):
    ws, root, conn, run_id = setup
    card = conn.execute("SELECT asset_id, variant_id FROM current_assets WHERE kind = 'carousel_card' "
                        "ORDER BY asset_id LIMIT 1").fetchone()
    conn.execute("UPDATE assets SET card_destination_url = ? WHERE asset_id = ?",
                 ("https://www.acme-data.example/cards/one?utm_source=linkedin", card["asset_id"]))
    fetcher = FakeFetcher()
    fetch_pages(conn, ws, run_id, fetcher)
    assert "https://www.acme-data.example/cards/one" in fetcher.calls
    assert _links(conn)[(card["variant_id"], "destination", card["asset_id"])] == page_id_for(
        run_id, "https://www.acme-data.example/cards/one")


def test_links_a_variant_no_longer_has_are_removed(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    vid = conn.execute("SELECT variant_id FROM ad_pages WHERE link_kind = 'destination' ORDER BY variant_id").fetchone()[0]
    conn.execute("UPDATE variants SET destination_url_clean = NULL, destination_url_raw = NULL WHERE variant_id = ?", (vid,))
    report = fetch_pages(conn, ws, _new_run(conn, ws), FakeFetcher())
    links = {k for k in _links(conn) if k[0] == vid}
    assert links == {(vid, "none", None)} and report.links_removed == 1


def _cli(monkeypatch, tmp_path, fetcher, note=None):
    monkeypatch.setattr(pages_stage, "build_fetcher", lambda ws: (fetcher, note))
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    return out


def test_cli_pages_command(setup, monkeypatch, tmp_path):
    ws, root, conn, run_id = setup
    fetcher = FakeFetcher()
    out = _cli(monkeypatch, tmp_path, fetcher, "providers.pages is firecrawl but no FIRECRAWL_API_KEY is set")
    assert cli.main(["-w", str(root), "pages", "--limit", "3"]) == 0
    text = out.getvalue()
    assert "note: providers.pages is firecrawl but no FIRECRAWL_API_KEY" in text
    assert "pages: urls" in text and "fetched 3," in text and "not fetched (limit)" in text
    run = conn.execute("SELECT * FROM runs ORDER BY started_at DESC, run_id DESC LIMIT 1").fetchone()
    manifest = json.loads(run["manifest"])
    assert run["status"] == "succeeded" and manifest["stages"] == ["pages"] and manifest["pages_limit"] == 3


def test_cli_run_with_pages_stage(setup, monkeypatch, tmp_path):
    ws, root, conn, run_id = setup
    out = _cli(monkeypatch, tmp_path, FakeFetcher())
    assert cli.main(["-w", str(root), "run", "--stages", "elements,pages"]) == 0
    text = out.getvalue()
    assert text.index("pages: urls") < text.index("elements:")  # pipeline order
    ready = conn.execute("SELECT COUNT(*) FROM elements WHERE element = 'match' AND skipped_reason IS NULL").fetchone()[0]
    assert ready > 0


def test_clean_url_is_the_dedup_key(setup):
    ws, root, conn, run_id = setup
    fetch_pages(conn, ws, run_id, FakeFetcher())
    urls = [r[0] for r in conn.execute("SELECT clean_url FROM pages")]
    assert len(urls) == len(set(urls)) and all(clean_url(u) == u for u in urls)
