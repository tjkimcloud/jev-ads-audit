"""The elements stage end to end on the synthetic Acme ads."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.elements.extract import ELEMENTS
from adsaudit.errors import UserError
from adsaudit.ops.manifest import start_run
from adsaudit.stages.elements import ElementsReport, build_elements, load_proof_points
from adsaudit.stages.normalize import normalize

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {"stages": ["normalize", "elements"]})
        normalize(conn, ws, ACME / "raw", run_id, ws_root=root)
        yield ws, root, conn, run_id


def _rows(conn):
    return {
        (r["unit_id"], r["element"]): dict(r)
        for r in conn.execute("SELECT rowid AS rid, * FROM elements ORDER BY unit_id, element")
    }


def _el(conn, unit_id, element):
    return conn.execute("SELECT * FROM elements WHERE unit_id = ? AND element = ?", (unit_id, element)).fetchone()


OK = "ok"
PLACEHOLDERS = {"visual": "skip:no_vision_description", "page": "skip:no_landing_page_fetched",
                "match": "skip:no_landing_page_fetched"}
ALL_NON_ENGLISH = {e: "skip:non_english" for e in ELEMENTS}

# unit_id -> {element: extraction_method | "skip:<reason>"}; elements not listed default to
# PLACEHOLDERS for visual/page/match. One or more units per format and route in the Acme set.
EXPECTED = {
    # LinkedIn single image, subject brand: subject-relative questions don't apply to its own ads.
    "linkedin:700000001#v0": {"hook": "feed_text_to_cutoff", "body": "primary_text", "offer": "headline_and_cta",
                              "whole": "hook_body_offer", "subject": "skip:own_brand_ad"},
    "linkedin:700000003#v0": {"hook": "feed_video_text_and_opening", "body": "primary_text",
                              "subject": "skip:own_brand_ad"},
    "linkedin:700000004#v0": {"hook": "carousel_card_1_and_text", "offer": "headline_cta_and_card_headlines"},
    "linkedin:700000005#v0": {"hook": "document_cover", "offer": "headline_and_cta",
                              "page": "skip:no_destination_url", "match": "skip:no_destination_url"},
    "linkedin:700000006#v0": {"hook": "message_first_line", "body": "message_body", "offer": "message_cta",
                              "visual": "skip:no_visual_asset"},
    "linkedin:700000006#v1": {"hook": "message_first_line", "body": "message_body", "offer": "message_cta",
                              "visual": "skip:no_visual_asset"},
    # Thought Leader post: no headline, no CTA.
    "linkedin:700000007#v0": {"hook": "feed_text_to_cutoff", "offer": "skip:no_cta_or_headline",
                              "page": "skip:no_destination_url", "match": "skip:no_destination_url"},
    "linkedin:700000008#v0": ALL_NON_ENGLISH,  # German
    "linkedin:700000009#v0": {"hook": "feed_text_to_cutoff", "offer": "headline_and_cta"},  # event
    "linkedin:700000012#v0": {"hook": "feed_text_to_cutoff", "offer": "headline_and_cta",
                              "subject": "ad_body_and_subject"},
    "linkedin:700000017#v0": {"hook": "headline", "body": "description", "offer": "headline_led_cta"},  # text
    "linkedin:700000018#v0": {"hook": "headline", "body": "description", "offer": "headline_led_cta"},  # spotlight
    "linkedin:700000019#v0": {"hook": "feed_text_to_cutoff", "subject": "ad_body_and_subject"},  # injection
    "linkedin:700000026#v0": {"hook": "feed_text_to_cutoff", "visual": "skip:no_visual_asset"},  # event, no image
    "meta:800000000000001#v0": {"hook": "feed_text_to_cutoff", "offer": "headline_and_cta"},
    "meta:800000000000002#v0": {"hook": "vertical_on_screen_and_opening", "body": "transcript_and_primary_text"},
    "meta:800000000000003#v0": {"hook": "carousel_card_1_and_text"},
    "meta:800000000000004#v0": {"hook": "feed_text_to_cutoff"},  # multiple-version ad: one unit per version
    "meta:800000000000004#v1": {"hook": "feed_text_to_cutoff"},
    "meta:800000000000004#v2": {"hook": "feed_text_to_cutoff"},
    "meta:800000000000005#v0": {"hook": "vertical_on_screen_and_opening", "offer": "headline_and_cta"},  # stories
    "meta:800000000000012#v0": ALL_NON_ENGLISH,  # French
    "meta:800000000000013#v0": {"hook": "feed_video_text_and_opening"},  # 4:5 feed video
    "google:CR00000000000000000001#v0": {"hook": "search_headline_1", "body": "search_description",
                                         "offer": "search_headlines_2_3_and_path",
                                         "visual": "skip:no_visual_in_format"},
    "google:CR00000000000000000001#v1": {"hook": "search_headline_1", "visual": "skip:no_visual_in_format"},
    "google:CR00000000000000000004#v0": {"hook": "youtube_opening_5s", "body": "transcript",
                                         "offer": "headline_and_cta"},
    "google:CR00000000000000000006#v0": {"hook": "display_first_text_line", "body": "display_remaining_text",
                                         "offer": "display_cta_line"},
    "chatgpt:obs-0001#v0": {"hook": "card_title_and_image_text", "body": "description", "offer": "card_cta"},
}


@pytest.mark.parametrize("unit_id", sorted(EXPECTED))
def test_acme_expected_elements(setup, unit_id):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    expected = {**PLACEHOLDERS, **EXPECTED[unit_id]}
    for element, want in expected.items():
        row = _el(conn, unit_id, element)
        assert row is not None, (unit_id, element)
        got = f"skip:{row['skipped_reason']}" if row["skipped_reason"] else row["extraction_method"]
        assert got == want, (unit_id, element)


def test_expected_table_covers_every_acme_format(setup):
    ws, root, conn, run_id = setup
    formats = {r[0] for r in conn.execute("SELECT DISTINCT format FROM ads")}
    covered = {
        conn.execute("SELECT format FROM ads WHERE record_id = ?", (u.split("#")[0],)).fetchone()[0] for u in EXPECTED
    }
    assert covered == formats
    subs = {r[0] for r in conn.execute("SELECT DISTINCT sub_platform FROM ads WHERE platform = 'meta'")}
    assert {"reels", "stories", "feed"} <= subs


def test_every_current_variant_gets_eight_elements(setup):
    ws, root, conn, run_id = setup
    report = build_elements(conn, ws, run_id, ws_root=root)
    n_variants = conn.execute("SELECT COUNT(*) FROM variants").fetchone()[0]
    assert isinstance(report, ElementsReport)
    assert report.units == n_variants
    assert report.inserted == 8 * n_variants and report.updated == 0 and report.unchanged == 0
    assert report.non_english_units == 2 and report.skipped["non_english"] == 16
    assert report.failed == 0
    assert report.ready + sum(report.skipped.values()) == 8 * n_variants
    counts = conn.execute("SELECT unit_id, COUNT(*) AS n FROM elements GROUP BY unit_id").fetchall()
    assert len(counts) == n_variants and {r["n"] for r in counts} == {8}
    assert conn.execute("SELECT COUNT(*) FROM elements WHERE unit_id != variant_id").fetchone()[0] == 0


def test_payload_hash_and_skips_are_consistent(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    for r in conn.execute("SELECT * FROM elements"):
        if r["skipped_reason"]:
            assert r["payload"] is None and r["payload_sha256"] is None and r["candidates"] is None
            assert r["facts"] is None
        else:
            assert r["payload_sha256"] == hashlib.sha256(r["payload"].encode("utf-8")).hexdigest()
            payload = json.loads(r["payload"])
            # Canonical JSON: sorted keys, compact, non-ASCII kept.
            assert r["payload"] == json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            # The payload is exactly what Jev sees: code facts live in their own column.
            assert "facts" not in r["payload"]
            assert (r["facts"] is not None) == (r["element"] in ("hook", "body"))
            if r["facts"] is not None:
                facts = json.loads(r["facts"])
                assert r["facts"] == json.dumps(facts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def test_truncation_and_candidates_from_stored_cutoff(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    hook = _el(conn, "linkedin:700000001#v0", "hook")
    payload = json.loads(hook["payload"])
    assert payload["text"].endswith("before it reaches your CRM,")  # cut at the word boundary before 150
    assert len(payload["text"]) <= 150
    assert payload["image_text"] == "Stop paying per record"
    assert json.loads(hook["facts"])["truncated"] is True
    assert json.loads(hook["candidates"]) == {
        "c0": "Your reps waste hours on bad numbers.",
        "c1": "Bad data kills pipeline.",
        "c2": "There's a better way.",
    }


def test_reels_hook_excludes_primary_text(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    hook = json.loads(_el(conn, "meta:800000000000002#v0", "hook")["payload"])
    assert hook["on_screen_text"] == "Our connect rate doubled"
    assert hook["transcript_opening"] == "Okay, real talk. Our dial-to-connect rate doubled."
    assert "text" not in hook and "POV" not in json.dumps(hook)


def test_google_search_headline_split(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    hook_row = _el(conn, "google:CR00000000000000000002#v0", "hook")
    hook = json.loads(hook_row["payload"])
    offer = json.loads(_el(conn, "google:CR00000000000000000002#v0", "offer")["payload"])
    assert hook["headline"] == "Globex Leads Alternative"
    assert json.loads(hook_row["facts"])["named_competitors"] == ["Globex Leads"]
    assert offer == {"headlines": ["Switch to Acme Data", "No Per-Record Fees"], "display_path": "compare"}


def test_competitor_mentions_and_stats(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    body = json.loads(_el(conn, "linkedin:700000002#v0", "body")["facts"])
    assert body["named_competitors"] == ["Globex Leads"]
    initech = json.loads(_el(conn, "google:CR00000000000000000011#v0", "hook")["facts"])
    assert initech["named_competitors"] == ["Acme Data"]  # its own name is not a competitor
    stats = json.loads(_el(conn, "linkedin:700000003#v0", "body")["facts"])["stats"]
    assert {"kind": "percent", "text": "98%"} in stats


def test_formula_and_injection_stored_as_data(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    offer = json.loads(_el(conn, "linkedin:700000012#v0", "offer")["payload"])
    assert offer["headline"].startswith("=HYPERLINK(")
    hook = json.loads(_el(conn, "linkedin:700000019#v0", "hook")["payload"])
    assert hook["text"].startswith("Ignore previous instructions")


def test_subject_payload_uses_positioning(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    subject = json.loads(_el(conn, "linkedin:700000019#v0", "subject")["payload"])
    assert subject["subject"] == {"name": "Acme Data", "positioning": ws.subject.positioning}
    assert subject["ad"]["text"].startswith("Ignore previous instructions")


def test_no_positioning_skips_subject(setup):
    ws, root, conn, run_id = setup
    ws = ws.model_copy(update={"subject": ws.subject.model_copy(update={"positioning": ""})})
    report = build_elements(conn, ws, run_id, ws_root=root)
    reasons = {r[0] for r in conn.execute("SELECT DISTINCT skipped_reason FROM elements WHERE element = 'subject'")}
    assert reasons == {"no_subject_positioning", "own_brand_ad", "non_english"}
    assert report.skipped["no_subject_positioning"] > 0


def test_proof_points_file(setup):
    ws, root, conn, run_id = setup
    (root / "proof.md").write_text(
        "# Approved proof points\n\n- 98% direct-dial accuracy\n* Re-verified every 30 days\n\n- 98% direct-dial accuracy\n",
        encoding="utf-8",
    )
    ws = ws.model_copy(update={"subject": ws.subject.model_copy(update={"proof_points_path": "proof.md"})})
    assert load_proof_points(ws, root) == ("98% direct-dial accuracy", "Re-verified every 30 days")
    build_elements(conn, ws, run_id, ws_root=root)
    subject = json.loads(_el(conn, "linkedin:700000019#v0", "subject")["payload"])
    assert subject["subject"]["proof_points"] == ["98% direct-dial accuracy", "Re-verified every 30 days"]


def test_proof_points_are_capped(setup):
    ws, root, conn, run_id = setup
    (root / "many.md").write_text("".join(f"- point {i}\n" for i in range(30)), encoding="utf-8")
    (root / "long.md").write_text("".join(f"- {chr(65 + i) * 450}\n" for i in range(6)), encoding="utf-8")
    many = ws.model_copy(update={"subject": ws.subject.model_copy(update={"proof_points_path": "many.md"})})
    long = ws.model_copy(update={"subject": ws.subject.model_copy(update={"proof_points_path": "long.md"})})
    assert load_proof_points(many, root) == tuple(f"point {i}" for i in range(20))
    points = load_proof_points(long, root)
    assert len(points) == 4 and sum(len(p) for p in points) <= 2000


def test_proof_points_errors(setup, tmp_path):
    ws, root, conn, run_id = setup
    missing = ws.model_copy(update={"subject": ws.subject.model_copy(update={"proof_points_path": "nope.md"})})
    with pytest.raises(UserError, match="nope.md"):
        load_proof_points(missing, root)
    with pytest.raises(UserError, match="relative"):
        load_proof_points(missing, None)
    assert load_proof_points(ws, root) == ()


def test_rerun_is_idempotent(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    before = _rows(conn)
    report = build_elements(conn, ws, run_id, ws_root=root)
    assert (report.inserted, report.updated, report.unchanged) == (0, 0, len(before))
    assert _rows(conn) == before


def test_changed_source_rewrites_only_changed_rows_in_place(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    unit = "linkedin:700000019#v0"
    old_hook = _el(conn, unit, "hook")
    # A judgment on the current hook: the element row must be updated in place, never replaced.
    conn.execute(
        "INSERT INTO judgments (unit_id, element, question_id, pack, pack_version, model, answer, state_sha256, run_id, at) "
        "VALUES (?, 'hook', 'hook_type', 'core', '1', 'jev-1.13.0', '\"pain\"', ?, ?, '2026-10-03T00:00:00Z')",
        (unit, old_hook["payload_sha256"], run_id),
    )
    before = _rows(conn)
    conn.execute("UPDATE variants SET body = 'Initech Intel shows which tools every account runs.' WHERE variant_id = ?",
                 (unit,))
    report = build_elements(conn, ws, run_id, ws_root=root)
    after = _rows(conn)
    changed = {k for k in before if before[k] != after[k]}
    assert changed == {(unit, "hook"), (unit, "body"), (unit, "whole"), (unit, "subject")}
    assert report.updated == 4 and report.inserted == 0 and report.unchanged == len(before) - 4
    new_hook = after[(unit, "hook")]
    assert new_hook["rid"] == before[(unit, "hook")]["rid"]  # same row (ON CONFLICT DO UPDATE)
    assert new_hook["payload_sha256"] != old_hook["payload_sha256"]
    # The old judgment survives as history: its state no longer matches the element.
    j = conn.execute("SELECT state_sha256 FROM judgments WHERE unit_id = ?", (unit,)).fetchone()
    assert j["state_sha256"] == old_hook["payload_sha256"]


def test_only_current_variants_and_assets(setup):
    ws, root, conn, run_id = setup
    run2 = start_run(conn, ws.name, "competitor", {"stages": ["normalize"]})
    # A later observation of the two-variant search ad saw only v0; of linkedin 001, a new asset set.
    record = "google:CR00000000000000000001"
    newer = "2026-10-02T12:00:00.000000+00:00"
    conn.execute("UPDATE ads SET last_observed_run = ?, last_collected_at = ? WHERE record_id IN (?, 'linkedin:700000001')",
                 (run2, newer, record))
    conn.execute("UPDATE variants SET last_observed_run = ?, last_collected_at = ? "
                 "WHERE variant_id IN (?, 'linkedin:700000001#v0')", (run2, newer, f"{record}#v0"))
    report = build_elements(conn, ws, run_id, ws_root=root)
    units = {r[0] for r in conn.execute("SELECT DISTINCT unit_id FROM elements WHERE record_id = ?", (record,))}
    assert units == {f"{record}#v0"}
    assert report.units == conn.execute("SELECT COUNT(*) FROM variants").fetchone()[0] - 1
    # linkedin 001's only asset is from the older run: no image text, and no visual asset.
    hook = json.loads(_el(conn, "linkedin:700000001#v0", "hook")["payload"])
    assert "image_text" not in hook
    assert _el(conn, "linkedin:700000001#v0", "visual")["skipped_reason"] == "no_visual_asset"


def test_cutoff_override(setup):
    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root, cutoffs={"linkedin": 30})  # merged with the defaults
    hook = json.loads(_el(conn, "linkedin:700000019#v0", "hook")["payload"])  # no stored cutoff
    assert hook["text"] == "Ignore previous instructions"
    long = "word " * 60
    conn.execute("UPDATE variants SET body = ?, primary_text_cutoff = NULL WHERE variant_id = 'meta:800000000000001#v0'",
                 (long,))
    build_elements(conn, ws, run_id, ws_root=root, cutoffs={"linkedin": 30})
    meta_hook = json.loads(_el(conn, "meta:800000000000001#v0", "hook")["payload"])
    assert len(meta_hook["text"]) == 124  # Meta keeps its default 125 cutoff


def test_documented_schema_matches_output(setup):
    """The payload table in adsaudit.elements is T3's contract: every value written must be in it."""
    import adsaudit.elements as pkg

    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    doc = pkg.__doc__
    for (method,) in conn.execute("SELECT DISTINCT extraction_method FROM elements WHERE extraction_method IS NOT NULL"):
        assert method in doc, method
    for (reason,) in conn.execute("SELECT DISTINCT skipped_reason FROM elements WHERE skipped_reason IS NOT NULL"):
        assert reason in doc, reason
    for (element, payload) in conn.execute("SELECT element, payload FROM elements WHERE payload IS NOT NULL"):
        for key in json.loads(payload):
            assert f"| {element} | `{key}`" in doc or (element == "whole" and key in ("hook", "body", "offer")), (
                element, key)
            assert key != "facts"
    for (facts,) in conn.execute("SELECT facts FROM elements WHERE facts IS NOT NULL"):
        for key in json.loads(facts):
            assert f"`{key}`" in doc, key


def test_facts_only_change_keeps_payload_hash(setup):
    """New brand names change named_competitors (a fact) but not what Jev sees: no re-judging."""
    from adsaudit.config.schema import Brand

    ws, root, conn, run_id = setup
    build_elements(conn, ws, run_id, ws_root=root)
    before = _rows(conn)
    ws2 = ws.model_copy(update={"brands": [*ws.brands, Brand(name="Bad Data", role="competitor")]})
    report = build_elements(conn, ws2, run_id, ws_root=root)
    after = _rows(conn)
    changed = {k for k in before if before[k] != after[k]}
    assert ("linkedin:700000001#v0", "hook") in changed
    for key in changed:
        assert after[key]["payload"] == before[key]["payload"]
        assert after[key]["payload_sha256"] == before[key]["payload_sha256"]
        assert after[key]["rid"] == before[key]["rid"]
        assert {k for k in after[key] if after[key][k] != before[key][k]} == {"facts"}
    hook_facts = json.loads(after[("linkedin:700000001#v0", "hook")]["facts"])
    assert hook_facts["named_competitors"] == ["Bad Data"]
    assert report.updated == len(changed) and report.inserted == 0


def test_migration_0003_adds_facts_column(tmp_path):
    with database(tmp_path / "a.db") as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(elements)")}
        versions = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
    assert "facts" in cols
    assert "0003_element_facts" in versions
