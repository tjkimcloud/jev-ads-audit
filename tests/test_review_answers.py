"""Answer shapes: labels, options, top probabilities and correction validation."""

import pytest

from adsaudit.review.answers import (
    AnswerError,
    confidence,
    human_label,
    jev_label,
    options,
    question_type,
    round_level,
    top_probabilities,
    validate_correction,
)
from tests.review_data import choice_answer, noul_answer, score_answer

CHOICE = choice_answer("stat", {"stat": 0.6, "question": 0.25, "claim": 0.1, "other": 0.05})
NOUL = noul_answer(0.3)
LEGEND = {"0": "vague", "1": "some", "2": "specific", "3": "very specific"}
SCORE = score_answer(2.5, {"0": 0.0, "1": 0.1, "2": 0.3, "3": 0.6}, LEGEND)


def test_question_type_from_type_or_keys():
    assert question_type(CHOICE) == "choice"
    assert question_type({"noul": 0.2}) == "noul"
    assert question_type({"score": 1.0, "legend": {}}) == "score"
    with pytest.raises(AnswerError):
        question_type({"x": 1})


def test_round_level_is_half_up():
    assert [round_level(x) for x in (0.49, 0.5, 1.5, 2.5, 2.99)] == [0, 1, 2, 3, 3]


def test_jev_labels():
    assert jev_label(CHOICE) == "stat"
    assert jev_label(noul_answer(0.5)) is True
    assert jev_label(noul_answer(0.49)) is False
    assert jev_label(SCORE) == 3


def test_options():
    assert [o["key"] for o in options(CHOICE)] == ["stat", "question", "claim", "other"]
    assert [o["key"] for o in options(NOUL)] == [True, False]
    assert options(SCORE)[1] == {"key": 1, "label": "some"}


def test_top_three_probabilities():
    assert [o["key"] for o in top_probabilities(CHOICE)] == ["stat", "question", "claim"]
    assert [o["key"] for o in top_probabilities(SCORE)] == [3, 2, 1]
    noul = top_probabilities(NOUL)
    assert noul[0]["key"] is False and noul[0]["p"] == pytest.approx(0.7)


def test_confidence_fallbacks():
    assert confidence(CHOICE, 0.9) == 0.9
    assert confidence(CHOICE, None) == 0.6
    assert confidence(NOUL, None) == pytest.approx(0.7)


def test_validate_correction():
    assert validate_correction(CHOICE, {"choice": "claim"}) == {"choice": "claim"}
    assert validate_correction(NOUL, {"noul": True}) == {"noul": True}
    assert validate_correction(SCORE, {"score": 0}) == {"score": 0}
    for answer, bad in [
        (CHOICE, {"choice": "nope"}),
        (CHOICE, {"choice": "claim", "extra": 1}),
        (CHOICE, "claim"),
        (NOUL, {"noul": 1}),
        (SCORE, {"score": 4}),
        (SCORE, {"score": True}),
        (SCORE, {"score": 1.0}),
    ]:
        with pytest.raises(AnswerError):
            validate_correction(answer, bad)


def test_human_label():
    assert human_label(CHOICE, "confirm", None) == "stat"
    assert human_label(CHOICE, "correct", {"choice": "other"}) == "other"
    assert human_label(SCORE, "correct", {"score": 1}) == 1
    assert human_label(NOUL, "skip", None) is None
