"""Reading Jev answers and human corrections, shared by the review page and eval.

Stored answer shapes (judgments.answer, from the live Jev check):
  choice: {"type": "choice", "choice": "<key>", "confidence": p, "probabilities": {key: p, ...}}
  noul:   {"type": "noul", "noul": p}                       (p = P(yes))
  score:  {"type": "score", "score": level (float, probability-weighted), "confidence": p,
           "legend": {"0": "...", ..., "N-1": "..."}, "probabilities": {"0": p, ...}}

Human corrections (reviews.corrected_answer, decision 'correct'):
  choice: {"choice": "<key>"}    noul: {"noul": true|false}    score: {"score": <int level>}

Labels compared in eval: choice key (exact), noul P(yes) >= 0.5 (bool), score level rounded
half up (int).
"""

from __future__ import annotations

import math
from typing import Any

QUESTION_TYPES = ("choice", "noul", "score")

def judgments_sql(*, current_variants_only: bool) -> str:
    """SELECT of each (unit, element, question)'s current judgment, with its element and ad.

    Current judgment: its state_sha256 equals the element's payload_sha256 (Jev saw the content as
    it is now), and among those the newest row (a newer pack version or model re-judged it).
    current_variants_only additionally drops elements of variants the ad no longer shows (the
    current_variants view): the review queue wants those; eval keeps them, since a review of what
    Jev saw stays a valid measurement after the ad changes.
    """
    variant_filter = (
        "AND e.variant_id IN (SELECT variant_id FROM current_variants)" if current_variants_only else ""
    )
    return f"""
SELECT j.judgment_id, j.unit_id, j.element, j.question_id, j.pack, j.pack_version, j.model,
       j.answer, j.probabilities, j.confidence, j.input_tokens, j.routed_to, j.at,
       e.record_id, e.variant_id, e.payload, a.platform, a.format, a.brand
FROM judgments j
JOIN elements e ON e.unit_id = j.unit_id AND e.element = j.element
JOIN ads a ON a.record_id = e.record_id
WHERE j.state_sha256 = e.payload_sha256
  {variant_filter}
  AND j.judgment_id = (
      SELECT MAX(j2.judgment_id) FROM judgments j2
      WHERE j2.unit_id = j.unit_id AND j2.element = j.element AND j2.question_id = j.question_id
        AND j2.state_sha256 = e.payload_sha256)
"""


# What the review page shows and accepts reviews for.
CURRENT_JUDGMENTS_SQL = judgments_sql(current_variants_only=True)


class AnswerError(ValueError):
    """A stored answer or a submitted correction doesn't have the expected shape."""


def question_type(answer: dict) -> str:
    t = answer.get("type") if isinstance(answer, dict) else None
    if t in QUESTION_TYPES:
        return t
    if isinstance(answer, dict):
        for key in QUESTION_TYPES:
            if key in answer:
                return key
    raise AnswerError(f"unrecognized answer shape: {sorted(answer) if isinstance(answer, dict) else answer!r}")


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise AnswerError(f"{what} must be a finite number, got {value!r}")
    return float(value)


def round_level(score: float) -> int:
    """Half up, so 1.5 -> 2 and 2.5 -> 3 (Python's round() would give 2 for both)."""
    return math.floor(score + 0.5)


def _score_keys(answer: dict) -> list[str]:
    keys = answer.get("legend") or answer.get("probabilities") or {}
    return sorted(keys, key=lambda k: int(k) if str(k).isdigit() else 0)


def options(answer: dict) -> list[dict[str, Any]]:
    """What a reviewer can pick: [{"key", "label"}]. Noul keys are true/false; score keys are int levels."""
    qtype = question_type(answer)
    if qtype == "choice":
        return [{"key": k, "label": k} for k in (answer.get("probabilities") or {})]
    if qtype == "noul":
        return [{"key": True, "label": "yes"}, {"key": False, "label": "no"}]
    legend = answer.get("legend") or {}
    return [{"key": int(k), "label": str(legend.get(k, k))} for k in _score_keys(answer)]


def jev_label(answer: dict) -> str | bool | int:
    qtype = question_type(answer)
    if qtype == "choice":
        choice = answer.get("choice")
        if not isinstance(choice, str):
            raise AnswerError(f"choice answer has no choice key: {choice!r}")
        return choice
    if qtype == "noul":
        return _number(answer.get("noul"), "noul") >= 0.5
    return round_level(_number(answer.get("score"), "score"))


def confidence(answer: dict, stored: float | None) -> float | None:
    """The confidence that Jev's *label* is right, for calibration.

    Score: the probability of the rounded level (Jev's own `confidence` is the top level's
    probability, which can belong to a different level than the rounded expected score, e.g.
    {0: .45, 1: .1, 2: .45} -> level 1 at 0.1). Otherwise, and when that probability is missing:
    the stored column, else Jev's, else max(p, 1-p) for noul.
    """
    if question_type(answer) == "score":
        p = (answer.get("probabilities") or {}).get(str(jev_label(answer)))
        if isinstance(p, (int, float)) and not isinstance(p, bool) and math.isfinite(p):
            return float(p)
    if stored is not None:
        return float(stored)
    value = answer.get("confidence")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    if question_type(answer) == "noul":
        p = _number(answer.get("noul"), "noul")
        return max(p, 1 - p)
    return None


def top_probabilities(answer: dict, k: int = 3) -> list[dict[str, Any]]:
    """Jev's k most likely answers, [{"key", "label", "p"}], most likely first."""
    qtype = question_type(answer)
    if qtype == "noul":
        p = _number(answer.get("noul"), "noul")
        return sorted(
            [{"key": True, "label": "yes", "p": p}, {"key": False, "label": "no", "p": 1 - p}],
            key=lambda o: -o["p"],
        )
    probabilities = answer.get("probabilities") or {}
    legend = answer.get("legend") or {}
    out = []
    for key, p in probabilities.items():
        if isinstance(p, bool) or not isinstance(p, (int, float)):
            continue
        if qtype == "score":
            out.append({"key": int(key), "label": str(legend.get(key, key)), "p": float(p)})
        else:
            out.append({"key": key, "label": key, "p": float(p)})
    out.sort(key=lambda o: -o["p"])
    return out[:k]


def validate_correction(answer: dict, corrected: Any) -> dict:
    """The correction normalized to its stored shape, or AnswerError."""
    qtype = question_type(answer)
    if not isinstance(corrected, dict) or set(corrected) != {qtype}:
        raise AnswerError(f"a {qtype} correction must be an object with exactly the key {qtype!r}")
    value = corrected[qtype]
    if qtype == "choice":
        allowed = list(answer.get("probabilities") or {})
        if not isinstance(value, str) or value not in allowed:
            raise AnswerError(f"choice must be one of {allowed}")
        return {"choice": value}
    if qtype == "noul":
        if not isinstance(value, bool):
            raise AnswerError("noul must be true or false")
        return {"noul": value}
    levels = [int(k) for k in _score_keys(answer)]
    if isinstance(value, bool) or not isinstance(value, int) or value not in levels:
        raise AnswerError(f"score must be one of the levels {levels}")
    return {"score": value}


def human_label(answer: dict, decision: str, corrected: dict | None) -> str | bool | int | None:
    """The reviewer's answer: Jev's for confirm, the correction for correct, None for skip."""
    if decision == "confirm":
        return jev_label(answer)
    if decision == "correct":
        return validate_correction(answer, corrected)[question_type(answer)]
    return None
