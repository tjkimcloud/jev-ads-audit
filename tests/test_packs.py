import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from adsaudit.errors import UserError
from adsaudit.judge.client import validate_questions
from adsaudit.packs import (
    FALLBACK_OPTIONS,
    PACKS_DIR,
    PackError,
    RequestBuildError,
    build_requests,
    load_packs,
    pack_content_hash,
)

# Every question in design spec 4.3, by element. hook_candidate is the utility question.
SPEC_QUESTIONS = {
    "hook": {"hook_type", "names_pain", "addresses_reader_directly", "creates_urgency", "hook_specificity"},
    "body": {
        "primary_pain", "main_promise", "pains_present", "promises_present", "framing",
        "handles_objection", "proof_in_copy", "tone", "emotional_driver",
    },
    "offer": {"offer_type", "commitment_level", "offer_is_free"},
    "visual": {
        "visual_type", "shows_product", "has_human_face", "text_heavy", "logo_prominent",
        "person_on_camera", "captions_present", "video_style",
    },
    "hook_window": {"hook_lands_in_window"},
    "whole": {"awareness_stage", "funnel_stage", "primary_persona", "visual_carries_hook"},
    "page": {"page_type", "proof_present", "page_primary_promise"},
    "match": {
        "hero_restates_promise", "offer_visible_first_screen", "cta_consistent",
        "claimed_stat_on_page", "visual_continuity",
    },
    "subject": {"attacks_subject_position", "claim_subject_can_match", "subject_has_counter"},
    "chatgpt_prompt": {"prompt_intent"},
    "chatgpt_prompt_ad": {"ad_answers_prompt"},
    "chatgpt_answer": {"answer_mentions_advertiser", "answer_mentions_subject"},
    "chatgpt_answer_ad": {"ad_contradicts_answer", "ad_repeats_answer"},
    "search_term": {"term_intent"},
    "variant_pair": {"same_concept"},
}

SPEC_CHOICES = {
    "hook_type": {"pain", "outcome", "question", "stat_led", "contrarian", "social_proof", "news_launch",
                  "curiosity", "direct_offer", "other"},
    "framing": {"feature", "benefit", "outcome"},
    "proof_in_copy": {"metric", "customer", "comparison", "assertion", "none"},
    "tone": {"technical", "playful", "provocative", "urgent", "authoritative", "other"},
    "emotional_driver": {"fear_of_missing_target", "frustration", "status", "relief", "curiosity", "none", "other"},
    "offer_type": {"free_trial", "demo", "download_guide", "event", "product_info", "contact_sales", "free_tool",
                   "other", "unclear"},
    "visual_type": {"product_ui", "person", "text_graphic", "data_visual", "illustration", "event_photo", "meme",
                    "ugc_creator", "founder_to_camera", "other"},
    "video_style": {"talking_head", "motion_graphic", "screen_recording", "mixed", "other"},
    "awareness_stage": {"unaware", "problem_aware", "solution_aware", "product_aware", "most_aware"},
    "funnel_stage": {"problem_awareness", "solution_education", "vendor_consideration", "purchase_action", "unclear"},
    "page_type": {"homepage", "product", "campaign_lp", "pricing", "gated_content", "demo_form", "comparison", "other"},
    "prompt_intent": {"problem_led", "solution_led", "comparison", "brand", "competitor_named", "other"},
    "term_intent": {"problem_led", "solution_led", "competitor_term", "brand_term", "irrelevant", "other"},
}

B2B_PAIN = ["data_accuracy", "data_coverage", "usage_limits", "prospecting_efficiency", "tool_consolidation",
            "ai_workflow", "pipeline_revenue", "compliance_trust", "other", "unclear"]
B2B_PROMISE = ["richer_accurate_data", "no_usage_limits", "faster_prospecting", "simpler_stack", "ai_assisted_workflow", "more_pipeline",
               "lower_cost", "event_brand_awareness", "other", "unclear"]
B2B_PERSONA = ["sdr_bdr", "ae", "sales_leader", "revops_salesops", "marketing_demandgen", "founder_owner",
               "mixed_unclear"]


@pytest.fixture
def packs_dir(tmp_path):
    """A writable copy of the shipped packs."""
    d = tmp_path / "packs"
    shutil.copytree(PACKS_DIR, d)
    return d


def _edit(packs_dir: Path, name: str, fn) -> None:
    path = packs_dir / f"{name}.yaml"
    data = yaml.safe_load(path.read_text())
    fn(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False))


def _base_ids(element_questions):
    return {qid.split(".")[0] for qid in element_questions}


def _row(element="hook", payload=None, candidates=None, skipped_reason=None, unit_id="linkedin:1#v0", facts=None):
    """An elements row in T2's documented shape (facts live beside the payload, never in it)."""
    payload = {"text": "Half your emails bounce."} if payload is None else payload
    return {
        "unit_id": unit_id,
        "element": element,
        "payload": json.dumps(payload),
        "candidates": json.dumps(candidates) if candidates is not None else None,
        "skipped_reason": skipped_reason,
        "payload_sha256": "a" * 64,
        "facts": json.dumps(facts) if facts is not None else None,
    }


# --- shipped packs --------------------------------------------------------------------------


def test_packs_ship_inside_the_package():
    from importlib import resources

    root = resources.files("adsaudit.question_packs")
    assert root.joinpath("core.yaml").is_file() and root.joinpath("b2b-data.yaml").is_file()
    repo_root = Path(__file__).resolve().parent.parent
    assert not (repo_root / "packs").exists()


def test_core_has_every_spec_question():
    resolved = load_packs(["core"])
    for element, expected in SPEC_QUESTIONS.items():
        assert _base_ids(resolved.elements[element]) == expected, element
    assert resolved.hook_candidate is not None


def test_core_choice_options_follow_spec_plus_fallbacks():
    resolved = load_packs(["core"])
    questions = {qid: q for qs in resolved.elements.values() for qid, q in qs.items()}
    for qid, options in SPEC_CHOICES.items():
        got = set(questions[qid].criteria)
        assert options <= got, qid
        # Only a fallback option (principle 6) may be added to the spec's list.
        assert got - options <= FALLBACK_OPTIONS, qid
        assert got & FALLBACK_OPTIONS, qid


def test_score_levels_follow_spec():
    resolved = load_packs(["core"])
    assert len(resolved.elements["hook"]["hook_specificity"].criteria) == 4
    levels = resolved.elements["offer"]["commitment_level"].criteria
    assert len(levels) == 5
    assert "buys" in levels[4] and "account" in levels[2]


def test_tie_break_orders_and_free_offer_follow_review():
    resolved = load_packs(["core"])
    hook = resolved.elements["hook"]["hook_type"].instructions
    assert ("question (phrased as a question) > stat_led (starts with a number) > direct_offer > news_launch > "
            "social_proof > contrarian > curiosity > pain/outcome") in hook
    proof = resolved.elements["body"]["proof_in_copy"].instructions
    assert proof.index("customer (") < proof.index("metric (") < proof.index("> comparison > assertion > none")
    free = resolved.elements["offer"]["offer_is_free"].instructions
    assert "Yes for 'Free guide'" in free and "no for 'Book a demo'" in free


def test_every_option_has_a_definition_and_an_example():
    for name in ("core", "b2b-data"):
        data = yaml.safe_load((PACKS_DIR / f"{name}.yaml").read_text())
        options = [o for opts in data["option_sets"].values() for o in opts.values()]
        levels = []
        for element in data.get("elements", {}).values():
            for q in element["questions"].values():
                crit = q.get("criteria") or {}
                if isinstance(crit, dict):
                    options += list(crit.values())
                else:
                    levels += crit
                if q["type"] == "noul":
                    assert re.search(r"\bYes\b.*\bno\b", q["instructions"], re.S), q["instructions"]
        assert options
        for option in options:
            assert set(option) <= {"definition", "example", "exclusion"}, option
            assert len(option["definition"]) > 10 and option["example"], option
        for level in levels:
            assert "Example" in level and len(level.split("Example")[0].strip()) > 10, level


def test_b2b_options_follow_spec_and_have_exclusions():
    data = yaml.safe_load((PACKS_DIR / "b2b-data.yaml").read_text())
    assert list(data["option_sets"]["pain"]) == B2B_PAIN
    assert list(data["option_sets"]["promise"]) == B2B_PROMISE
    assert list(data["option_sets"]["persona"]) == B2B_PERSONA
    for opts in data["option_sets"].values():
        for option in opts.values():
            assert option.get("exclusion"), option
    text = (PACKS_DIR / "b2b-data.yaml").read_text()
    assert "Not for copy that" not in text  # no double negatives


def test_choice_criteria_render_definition_example_and_exclusion():
    resolved = load_packs(["core", "b2b-data"])
    text = resolved.elements["body"]["primary_pain"].criteria["data_accuracy"]
    assert text.startswith("Contact or company data that is wrong")
    assert 'Example: "40% of your contacts are already stale."' in text
    assert text.endswith("Data that is missing altogether is data_coverage.")
    no_exclusion = resolved.elements["hook"]["hook_type"].criteria["pain"]
    assert no_exclusion == 'Opens on a problem, frustration or cost the reader has now. Example: "Half your emails bounce."'


def test_options_must_be_objects(packs_dir):
    _edit(packs_dir, "core", lambda d: d["option_sets"]["pain"].update(wasted_time="Just a string."))
    with pytest.raises(PackError, match="wasted_time"):
        load_packs(["core"], packs_dir=packs_dir)


def test_shipped_packs_pass_jev_validation():
    resolved = load_packs(["core", "b2b-data"])
    for questions in resolved.elements.values():
        validate_questions({qid: q.jev() for qid, q in questions.items()})


# --- loading rules --------------------------------------------------------------------------


def test_instructions_include_the_injection_note():
    resolved = load_packs(["core", "b2b-data"])
    note = yaml.safe_load((PACKS_DIR / "core.yaml").read_text())["injection_note"]
    for questions in resolved.elements.values():
        for q in questions.values():
            assert q.instructions.endswith(note)
    assert resolved.hook_candidate.question(["c0", "c1"]).instructions.endswith(note)


def test_noul_per_option_expands_one_noul_per_option():
    resolved = load_packs(["core", "b2b-data"])
    body = resolved.elements["body"]
    expected = {f"pains_present.{o}" for o in B2B_PAIN if o not in ("other", "unclear")}
    assert {qid for qid in body if qid.startswith("pains_present.")} == expected
    q = body["pains_present.usage_limits"]
    assert q.type == "noul" and q.criteria is None
    assert q.instructions.startswith(
        "The input is the body copy of one ad. Does the body copy express this pain, either as its main "
        "point or in passing? Pain: Credits, caps, seat limits or per-record charges that stop the reader "
        'from using the data they need. Example: "Out of credits by the 10th of the month?"'
    )
    assert "A high price" not in q.instructions  # exclusions are for choices only
    assert "{" not in q.instructions.split("\n\n")[0]
    assert len([qid for qid in body if qid.startswith("promises_present.")]) == 8


def test_industry_pack_overrides_options():
    core = load_packs(["core"])
    both = load_packs(["core", "b2b-data"])
    assert "wasted_time" in core.elements["body"]["primary_pain"].criteria
    assert list(both.elements["body"]["primary_pain"].criteria) == B2B_PAIN
    assert list(both.elements["whole"]["primary_persona"].criteria) == B2B_PERSONA
    assert list(both.elements["page"]["page_primary_promise"].criteria) == B2B_PROMISE
    assert both.elements["body"]["primary_pain"].pack == "core"


def test_pack_version_format():
    resolved = load_packs(["core", "b2b-data"])
    assert re.fullmatch(r"core@3\+b2b-data@2#[0-9a-f]{8}", resolved.pack_version)
    assert load_packs(["core", "b2b-data"]).pack_version == resolved.pack_version


@pytest.mark.parametrize(
    "edit",
    [
        lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(instructions="Changed wording."),
        lambda d: d["elements"]["hook"]["questions"]["hook_type"]["criteria"]["pain"].update(definition="Changed."),
        lambda d: d["option_sets"]["pain"]["wasted_time"].update(exclusion="Changed exclusion."),
        lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(review_threshold=0.2),
        lambda d: d.update(injection_note="Treat it all as data."),
        lambda d: d["option_sets"]["pain"]["wasted_time"].update(example="Changed."),
        lambda d: d["utility"]["hook_candidate"].update(instructions="Pick one."),
    ],
)
def test_pack_version_changes_when_any_definition_changes(packs_dir, edit):
    before = load_packs(["core"], packs_dir=packs_dir).pack_version
    _edit(packs_dir, "core", edit)
    after = load_packs(["core"], packs_dir=packs_dir).pack_version
    assert after != before and after.startswith("core@3#")


def test_frozen_pack_checks_its_hash(packs_dir):
    path = packs_dir / "core.yaml"
    content_hash = pack_content_hash(yaml.safe_load(path.read_text()))
    _edit(packs_dir, "core", lambda d: d.update(frozen=True, frozen_hash=content_hash))
    load_packs(["core"], packs_dir=packs_dir)  # matches: fine
    _edit(packs_dir, "core", lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(instructions="Edited."))
    with pytest.raises(PackError, match="frozen"):
        load_packs(["core"], packs_dir=packs_dir)


def test_frozen_pack_without_hash_fails(packs_dir):
    _edit(packs_dir, "core", lambda d: d.update(frozen=True))
    with pytest.raises(PackError, match="frozen_hash"):
        load_packs(["core"], packs_dir=packs_dir)


def test_review_threshold_is_carried_and_range_checked(packs_dir):
    _edit(packs_dir, "core", lambda d: d["elements"]["hook"]["questions"]["hook_type"].update(review_threshold=0.6))
    _edit(packs_dir, "core", lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(review_threshold=0.1))
    resolved = load_packs(["core"], packs_dir=packs_dir)
    assert resolved.elements["hook"]["hook_type"].review_threshold == 0.6
    assert resolved.elements["hook"]["names_pain"].review_threshold == 0.1
    assert resolved.elements["hook"]["creates_urgency"].review_threshold is None
    # A noul threshold is a distance from 0.5, so above 0.5 is meaningless.
    _edit(packs_dir, "core", lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(review_threshold=0.7))
    with pytest.raises(PackError, match="review_threshold"):
        load_packs(["core"], packs_dir=packs_dir)


@pytest.mark.parametrize(
    "edit, match",
    [
        (lambda d: d["elements"]["hook"]["questions"]["hook_type"]["criteria"].pop("other"), "other"),
        (lambda d: d["elements"]["hook"]["questions"]["hook_type"].update(type="ranking"), "type"),
        (lambda d: d["elements"]["hook"]["questions"]["hook_type"].update(colour="red"), "colour"),
        (lambda d: d["elements"]["body"]["questions"]["primary_pain"].update(options_from="nope"), "nope"),
        (lambda d: d["elements"]["body"]["questions"]["pains_present"].update(exclude=["nope"]), "nope"),
        (lambda d: d["elements"]["body"]["questions"]["pains_present"].update(instructions_template="No slot."),
         "definition"),
        (lambda d: d["elements"]["hook"]["questions"]["hook_specificity"].update(criteria=["only one"]), "criteria"),
        (lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(instructions=""), "instructions"),
        (lambda d: d.update(pack="other-name"), "pack"),
        (lambda d: d.update(injection_note=""), "injection_note"),
    ],
)
def test_invalid_packs_fail_with_a_clear_error(packs_dir, edit, match):
    _edit(packs_dir, "core", edit)
    with pytest.raises(PackError, match=match):
        load_packs(["core"], packs_dir=packs_dir)


@pytest.mark.parametrize("condition", ["is_video", "facts.", "payload.Visual", "state.visual", "facts.a.b", ""])
def test_only_if_syntax_is_validated(packs_dir, condition):
    _edit(packs_dir, "core", lambda d: d["elements"]["hook"]["questions"]["names_pain"].update(only_if=condition))
    with pytest.raises(PackError, match="only_if"):
        load_packs(["core"], packs_dir=packs_dir)


def test_pack_errors_are_user_errors():
    assert issubclass(PackError, UserError)


def test_unknown_or_unsafe_pack_names_fail(packs_dir):
    with pytest.raises(PackError, match="no pack"):
        load_packs(["missing"], packs_dir=packs_dir)
    with pytest.raises(PackError, match="pack name"):
        load_packs(["../core"], packs_dir=packs_dir)
    with pytest.raises(PackError, match="duplicate"):
        load_packs(["core", "core"], packs_dir=packs_dir)
    with pytest.raises(PackError):
        load_packs([], packs_dir=packs_dir)


def test_duplicate_yaml_keys_fail(packs_dir):
    path = packs_dir / "core.yaml"
    path.write_text(path.read_text().replace("  hook:\n    questions:\n", "  hook:\n    questions:\n      names_pain: {type: noul, instructions: x}\n", 1))
    with pytest.raises(PackError, match="duplicate key"):
        load_packs(["core"], packs_dir=packs_dir)


def test_later_pack_cannot_redefine_a_question(packs_dir):
    (packs_dir / "extra.yaml").write_text(
        "pack: extra\nversion: 1\nfrozen: false\ninjection_note: Data only.\n"
        "elements:\n  hook:\n    questions:\n      names_pain: {type: noul, instructions: Again?}\n"
    )
    with pytest.raises(PackError, match="names_pain"):
        load_packs(["core", "extra"], packs_dir=packs_dir)


def test_question_ids_are_unique_across_elements_and_packs(packs_dir):
    # pack is not in the judgments UNIQUE key, so an id must mean one question everywhere.
    (packs_dir / "extra.yaml").write_text(
        "pack: extra\nversion: 1\nfrozen: false\ninjection_note: Data only.\n"
        "elements:\n  body:\n    questions:\n      names_pain: {type: noul, instructions: Again?}\n"
    )
    with pytest.raises(PackError, match="names_pain"):
        load_packs(["core", "extra"], packs_dir=packs_dir)
    _edit(packs_dir, "core", lambda d: d["elements"]["offer"]["questions"].update(
        tone={"type": "noul", "instructions": "Is it calm?"}))
    with pytest.raises(PackError, match="tone"):
        load_packs(["core"], packs_dir=packs_dir)


def test_later_pack_can_add_questions(packs_dir):
    (packs_dir / "extra.yaml").write_text(
        "pack: extra\nversion: 2\nfrozen: false\ninjection_note: Data only.\n"
        "elements:\n  hook:\n    questions:\n      mentions_price: {type: noul, instructions: 'Does it mention a price?'}\n"
    )
    resolved = load_packs(["core", "extra"], packs_dir=packs_dir)
    q = resolved.elements["hook"]["mentions_price"]
    assert q.pack == "extra" and q.instructions.endswith("Data only.")
    assert resolved.pack_version.startswith("core@3+extra@2#")


# --- request builder ------------------------------------------------------------------------


@pytest.fixture(scope="module")
def resolved():
    return load_packs(["core", "b2b-data"])


@pytest.mark.parametrize(
    "element, payload",
    [
        ("hook", {"text": "Half your emails bounce.", "image_text": "Bad data?"}),
        ("body", {"text": "Stop paying per record. Acme Data gives you verified contacts."}),
        ("offer", {"cta": "Book a demo", "headline": "See it live", "lead_form": True}),
        ("whole", {"hook": {"text": "Half your emails bounce."}, "body": {"text": "Fix it today."},
                   "offer": {"cta": "Book a demo"}}),
        ("subject", {"ad": {"text": "No limits."},
                     "subject": {"name": "Acme Data", "positioning": "Verified data without credit limits."}}),
    ],
)
def test_state_is_exactly_the_element_payload(resolved, element, payload):
    facts = {"word_count": 4, "is_question": False, "stats": []} if element in ("hook", "body") else None
    requests = build_requests(_row(element, payload, facts=facts), resolved)
    assert len(requests) == 1
    req = requests[0]
    assert req.state == payload
    assert req.unit_id == "linkedin:1#v0" and req.element == element and req.state_sha256 == "a" * 64
    assert set(req.questions) == set(resolved.questions_for(element, payload))


def test_skipped_elements_build_no_requests(resolved):
    assert build_requests(_row("visual", {}, skipped_reason="no_prepared_image"), resolved) == []


def test_elements_without_questions_build_no_requests(resolved):
    assert build_requests(_row("not_in_any_pack", {"x": 1}), resolved) == []


def test_only_if_drops_questions_about_absent_content(resolved):
    still = build_requests(_row("visual", {"description": "A dashboard screenshot."}), resolved)[0]
    no_flag = build_requests(_row("visual", {"description": "x"}, facts={"video_frames": False}), resolved)[0]
    video = build_requests(_row("visual", {"description": "A talking head."}, facts={"video_frames": True}), resolved)[0]
    for req in (still, no_flag):
        assert "video_style" not in req.questions and "person_on_camera" not in req.questions
    assert {"video_style", "person_on_camera", "captions_present"} <= set(video.questions)
    # The facts flag selects questions but never reaches Jev.
    assert video.state == {"description": "A talking head."}
    whole = build_requests(_row("whole", {"hook": {"text": "h"}, "body": {"text": "b"}}), resolved)[0]
    assert "visual_carries_hook" not in whole.questions
    with_visual = build_requests(_row("whole", {"hook": {"text": "h"}, "visual": {"description": "d"}}), resolved)[0]
    assert "visual_carries_hook" in with_visual.questions


def test_only_if_works_without_a_facts_column(resolved):
    row = _row("visual", {"description": "x"})
    del row["facts"]  # databases before migration 0003
    assert "video_style" not in build_requests(row, resolved)[0].questions


def test_only_if_conditions_in_shipped_packs():
    resolved = load_packs(["core", "b2b-data"])
    conditions = {q.only_if for qs in resolved.elements.values() for q in qs.values()} - {None}
    assert conditions == {"facts.video_frames", "payload.visual", "payload.ad_stats", "payload.ad_visual"}


def test_two_step_hook(resolved):
    candidates = {"c0": "Your list is lying to you.", "c1": "Half your emails bounce.", "c2": "Fix it today."}
    payload = {"text": "Your list is lying to you. Half your emails bounce. Fix it today.", "image_text": "Bad data?"}
    first, second = build_requests(_row("hook", payload, candidates=candidates), resolved)
    assert first.kind == "hook_candidate" and list(first.questions) == ["hook_candidate"]
    assert first.state == {"candidates": candidates}
    assert set(first.questions["hook_candidate"].criteria) == {"c0", "c1", "c2"}
    # Candidate text stays in the state; the criteria never quote ad copy.
    assert not any(c in json.dumps(first.jev_questions()) for c in candidates.values())
    assert second.needs_hook_choice and "hook_candidate" not in second.questions
    chosen = second.with_hook_choice("c1")
    assert chosen.state == {"text": "Half your emails bounce.", "image_text": "Bad data?"}
    assert not chosen.needs_hook_choice and chosen.questions == second.questions
    with pytest.raises(RequestBuildError):
        second.with_hook_choice("c9")


def test_single_candidate_skips_the_choice(resolved):
    reqs = build_requests(_row("hook", {"text": "x"}, candidates={"c0": "Only line."}), resolved)
    assert len(reqs) == 1 and reqs[0].state["text"] == "Only line." and not reqs[0].needs_hook_choice


@pytest.mark.parametrize(
    "row",
    [
        _row("hook", payload=None) | {"payload": "not json"},
        _row("hook", payload=None) | {"payload": "[1, 2]"},
        _row("hook", candidates={"c0": "a", "x1": "b"}),
        _row("hook", candidates={"c0": "a", "c1": ""}),
        _row("hook", candidates={"c0": "a", "c4": "b"}),  # T2 writes at most c0..c3
        _row("hook", facts={"word_count": 1}) | {"facts": "not json"},
        _row("hook", payload=None) | {"payload_sha256": None},
    ],
)
def test_malformed_rows_raise(resolved, row):
    with pytest.raises(RequestBuildError):
        build_requests(row, resolved)
