"""Review queue: human-routed first, then a stratified random sample, capped by review capacity."""

import pytest

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.review.queue import SECONDS_PER_JUDGMENT, build_queue, capacity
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
