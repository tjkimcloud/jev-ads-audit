"""Review queue: human-routed first, then a stratified random sample, capped by review capacity."""

import pytest

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.review.queue import (
    FOCUS_QUESTIONS,
    SECONDS_PER_JUDGMENT,
    SECONDS_PER_ROW,
    ad_capacity,
    build_ad_queue,
    build_queue,
    capacity,
)
from tests.review_data import (
    WORKSPACE,
    add_ad,
    add_element,
    add_judgment,
    add_review,
    add_run,
    add_variant,
    choice_answer,
    noul_answer,
)


def _ws(minutes=45):
    return Workspace.model_validate({**WORKSPACE, "review_capacity_minutes": minutes})


@pytest.fixture
def conn(tmp_path):
    with database(tmp_path / "audit.db") as c:
        add_run(c)
        yield c


def _unit(conn, n, *, platform="linkedin", brand="Acme Data"):
    variant = add_ad(conn, f"{platform}:{n}", platform=platform, brand=brand)
    return variant, add_element(conn, variant, "hook", {"hook_text": f"Hook {n}"})


def _judge(conn, variant, state, qid="names_pain", **kw):
    return add_judgment(conn, variant, "hook", qid, noul_answer(0.9), state_sha256=state, **kw)


def test_capacity_is_minutes_at_twenty_seconds_each():
    assert SECONDS_PER_JUDGMENT == 20
    assert capacity(_ws(45)) == 135
    assert capacity(_ws(1)) == 3
    assert capacity(_ws(0)) == 0


def test_human_routed_come_first_oldest_first(conn):
    ids = {}
    for n in range(4):
        v, s = _unit(conn, n)
        ids[n] = _judge(conn, v, s)
    v, s = _unit(conn, 10)
    newer = _judge(conn, v, s, routed_to="human", at="2026-10-03T05:00:00+00:00")
    v, s = _unit(conn, 11)
    older = _judge(conn, v, s, routed_to="human", at="2026-10-02T05:00:00+00:00")
    queue = build_queue(conn, _ws(), seed=1)
    assert queue[:2] == [older, newer]
    assert sorted(queue[2:]) == sorted(ids.values())


def test_capacity_caps_queue_and_overflow_rolls_oldest_first(conn):
    human = []
    for n in range(5):
        v, s = _unit(conn, n)
        human.append(_judge(conn, v, s, routed_to="human", at=f"2026-10-0{n + 1}T00:00:00+00:00"))
    v, s = _unit(conn, 9)
    _judge(conn, v, s)
    queue = build_queue(conn, _ws(1), seed=1)  # 1 minute = 3 judgments
    assert queue == human[:3]


def test_zero_capacity_gives_empty_queue(conn):
    v, s = _unit(conn, 1)
    _judge(conn, v, s, routed_to="human")
    assert build_queue(conn, _ws(0), seed=1) == []


def test_only_current_judgments(conn):
    v, s = _unit(conn, 1)
    stale = _judge(conn, v, "0" * 64, routed_to="human")  # judged an earlier payload
    old_pack = _judge(conn, v, s, pack_version="core@0#00000000")
    current = _judge(conn, v, s)
    queue = build_queue(conn, _ws(), seed=1)
    assert queue == [current]
    assert stale not in queue and old_pack not in queue


def test_only_elements_of_current_variants(conn):
    v, s = _unit(conn, 1)
    current = _judge(conn, v, s)
    old_variant = add_variant(conn, "linkedin:1", 1, current=False)  # no longer shown in the ad
    s_old = add_element(conn, old_variant, "hook", {"hook_text": "Old hook"})
    _judge(conn, old_variant, s_old, routed_to="human")
    assert build_queue(conn, _ws(), seed=1) == [current]


def test_reviewed_judgments_leave_the_queue_but_skipped_stay(conn):
    v, s = _unit(conn, 1)
    confirmed = _judge(conn, v, s, qid="a")
    corrected = _judge(conn, v, s, qid="b")
    skipped = _judge(conn, v, s, qid="c")
    add_review(conn, confirmed, "confirm")
    add_review(conn, corrected, "correct", {"noul": False})
    add_review(conn, skipped, "skip")
    assert build_queue(conn, _ws(), seed=1) == [skipped]


def test_random_sample_is_stratified_across_platform_format_brand(conn):
    li, meta = [], []
    for n in range(6):
        v, s = _unit(conn, n, platform="linkedin")
        li.append(_judge(conn, v, s))
    for n in range(2):
        v, s = _unit(conn, 100 + n, platform="meta", brand="Globex Leads")
        meta.append(_judge(conn, v, s))
    queue = build_queue(conn, _ws(), seed=7)
    # Round-robin over strata: both Meta judgments appear within the first four picks.
    assert set(meta) <= set(queue[:4])
    assert sorted(queue) == sorted(li + meta)


def test_random_order_is_seeded(conn):
    for n in range(12):
        v, s = _unit(conn, n)
        _judge(conn, v, s)
    assert build_queue(conn, _ws(), seed=3) == build_queue(conn, _ws(), seed=3)
    orders = {tuple(build_queue(conn, _ws(), seed=k)) for k in range(5)}
    assert len(orders) > 1


def test_choice_judgments_are_queued_too(conn):
    v, s = _unit(conn, 1)
    j = add_judgment(conn, v, "hook", "hook_type", choice_answer("stat", {"stat": 0.7, "question": 0.3}), state_sha256=s)
    assert build_queue(conn, _ws(), seed=1) == [j]


# -- ad view: one screen per creative unit ------------------------------------------------------


def _ad(conn, n, *, brand="Acme Data", platform="linkedin", qids=("hook_type", "names_pain"), **kw):
    variant, state = _unit(conn, n, platform=platform, brand=brand)
    return variant, [_judge(conn, variant, state, qid=q, **kw) for q in qids]


def test_ad_capacity_is_minutes_at_eight_seconds_per_row():
    assert SECONDS_PER_ROW == 8
    assert ad_capacity(_ws(45)) == 337
    assert ad_capacity(_ws(1)) == 7
    assert ad_capacity(_ws(0)) == 0


def test_focus_list_is_exactly_the_eight_questions():
    assert FOCUS_QUESTIONS == (
        "hook_type", "primary_pain", "main_promise", "offer_type",
        "proof_in_copy", "primary_persona", "awareness_stage", "tone",
    )


def test_ad_queue_groups_judgments_by_unit(conn):
    v1, j1 = _ad(conn, 1)
    v2, j2 = _ad(conn, 2)
    queue = build_ad_queue(conn, _ws(), seed=1)
    assert sorted((a.unit_id, tuple(a.judgment_ids)) for a in queue) == sorted([(v1, tuple(j1)), (v2, tuple(j2))])


def test_ad_queue_only_current_unreviewed_judgments(conn):
    v, state = _unit(conn, 1)
    current = _judge(conn, v, state, qid="a")
    _judge(conn, v, "0" * 64, qid="stale")
    done = _judge(conn, v, state, qid="b")
    skipped = _judge(conn, v, state, qid="c")
    add_review(conn, done, "confirm")
    add_review(conn, skipped, "skip")
    old = add_variant(conn, "linkedin:1", 1, current=False)
    _judge(conn, old, add_element(conn, old, "hook", {"hook_text": "Old"}), qid="a")
    [item] = build_ad_queue(conn, _ws(), seed=1)
    assert item.unit_id == v and item.judgment_ids == [current, skipped]


def test_ad_queue_question_filter_matches_ids_and_per_option_ids(conn):
    v, state = _unit(conn, 1)
    keep = _judge(conn, v, state, qid="hook_type")
    per_option = _judge(conn, v, state, qid="pains_present.high_cost")
    _judge(conn, v, state, qid="names_pain")
    [item] = build_ad_queue(conn, _ws(), seed=1, questions=["hook_type", "pains_present"])
    assert item.judgment_ids == [keep, per_option]
    v2, _ = _ad(conn, 2, qids=("names_pain",))
    assert [a.unit_id for a in build_ad_queue(conn, _ws(), seed=1, questions=["hook_type"])] == [v]


def test_ad_queue_capacity_counts_rows_and_keeps_whole_ads(conn):
    for n in range(5):
        _ad(conn, n, qids=("a", "b", "c"))
    queue = build_ad_queue(conn, _ws(1), seed=1)  # 7 rows fit: two whole ads of 3
    assert len(queue) == 2
    assert all(len(a.judgment_ids) == 3 for a in queue)


def test_ad_queue_always_holds_one_ad_even_if_it_overflows(conn):
    _ad(conn, 1, qids=tuple(f"q{i}" for i in range(10)))
    assert len(build_ad_queue(conn, _ws(1), seed=1)) == 1
    assert build_ad_queue(conn, _ws(0), seed=1) == []


def test_ads_cap_is_stratified_across_brands(conn):
    acme = [_ad(conn, n)[0] for n in range(6)]
    globex = [_ad(conn, 100 + n, brand="Globex Leads")[0] for n in range(2)]
    for seed in range(5):
        queue = build_ad_queue(conn, _ws(), seed=seed, max_ads=2)
        units = [a.unit_id for a in queue]
        assert len(units) == 2
        assert len(set(units) & set(acme)) == 1 and len(set(units) & set(globex)) == 1


def test_ad_queue_puts_ads_with_human_routed_judgments_first_within_a_brand(conn):
    plain = [_ad(conn, n)[0] for n in range(4)]
    routed, _ = _ad(conn, 50, routed_to="human")
    queue = build_ad_queue(conn, _ws(), seed=3)
    assert queue[0].unit_id == routed
    assert {a.unit_id for a in queue[1:]} == set(plain)


def test_ad_queue_is_seeded(conn):
    for n in range(10):
        _ad(conn, n, brand="Acme Data" if n % 2 else "Globex Leads")
    ids = lambda s: [a.unit_id for a in build_ad_queue(conn, _ws(), seed=s)]  # noqa: E731
    assert ids(3) == ids(3)
    assert len({tuple(ids(k)) for k in range(6)}) > 1


def test_card_queue_honours_question_filter_and_ads_cap(conn):
    v1, (a1, _) = _ad(conn, 1)
    _ad(conn, 2, brand="Globex Leads")
    _ad(conn, 3)
    queue = build_queue(conn, _ws(), seed=1, questions=["hook_type"])
    assert len(queue) == 3 and a1 in queue
    capped = build_queue(conn, _ws(), seed=1, max_ads=2)
    assert len(capped) == 4
