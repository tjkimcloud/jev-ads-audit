"""Eval: how far Jev's judgments can be trusted, measured against human reviews.

- Agreement per question: each reviewed current judgment (latest confirm/correct review wins;
  skips don't count) vs the reviewer's answer. Choice: exact key. Noul: P(yes) >= 0.5. Score:
  the level rounded half up. Reported with n, %, a Wilson 95% interval and, for choice questions,
  a confusion table (rows Jev, columns human).
- Calibration: the same pairs bucketed by confidence decile, mean confidence vs observed agreement.
- Repeatability (repeat=N, needs confirm=True because it calls the real Jev and costs money):
  re-asks Jev about N random units of current variants, bypassing the cache, and reports the
  per-question disagreement rate and mean absolute probability difference against the stored
  judgment. Results live only in the report: judgments are never written. Each call goes through
  the spend guard (bucket "jev") and its cost is recorded under the eval run, stage "eval".

Interpretations (where the plan left a choice open):
  1. Which reviews count: those of current judgments (content unchanged, newest pack/model),
     even when the ad no longer shows that variant, since a review of what Jev saw stays a valid
     measurement. Reviews of superseded judgments are excluded and counted in the report.
  2. "Mean absolute probability difference": for choice and score, the mean over the union of
     option keys of |p_stored - p_repeat|; for noul, |P(yes)_stored - P(yes)_repeat|.
  Score calibration uses the probability of the rounded level as the confidence.

The report is written to <ws_root>/reports/eval-<run_id>.md. Every table cell is escaped (see
md_cell), since option keys and question ids end up there.
"""

from __future__ import annotations

import json
import math
import random
import re
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adsaudit.config.schema import Workspace
from adsaudit.errors import UserError
from adsaudit.judge.client import JevFatalError, JevResult, JevTransientError, call_jev
from adsaudit.ops.failures import record_failure
from adsaudit.ops.manifest import utc_now
from adsaudit.ops.estimate import bucket_for
from adsaudit.ops.prices import PRICES, PROVIDER_PRICES
from adsaudit.ops.spend_guard import BudgetExceeded, SpendGuard
from adsaudit.review.answers import (
    AnswerError,
    confidence,
    human_label,
    jev_label,
    judgments_sql,
    question_type,
)

Z95 = 1.959963984540054
DEFAULT_REQUEST_TOKENS = 1000  # reservation size when no stored judgment says how big a request is
_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_LINE_BREAKS = re.compile(r"\r\n|[\r\n  \x0b\x0c\x85]")

# (element row) -> [(state, questions), ...]: the requests the judge stage would send for it.
RequestsFor = Callable[[sqlite3.Row], Iterable[tuple[Any, dict]]]


@dataclass(frozen=True)
class QuestionAgreement:
    question_id: str
    qtype: str
    n: int
    agree: int
    pct: float | None
    ci_low: float | None
    ci_high: float | None
    confusion: dict[str, dict[str, int]] | None  # choice only: jev key -> human key -> count


@dataclass(frozen=True)
class CalibrationBucket:
    lo: float
    hi: float
    n: int
    agree: int
    mean_confidence: float
    pct: float


@dataclass(frozen=True)
class RepeatStat:
    question_id: str
    n: int
    disagreements: int
    rate: float
    mean_abs_diff: float


@dataclass
class EvalReport:
    run_id: str
    report_path: Path
    agreement: list[QuestionAgreement]
    calibration: list[CalibrationBucket]
    pack_versions: list[str]
    invalid_reviews: int = 0
    repeat_requested: int = 0
    repeat: list[RepeatStat] | None = None
    repeat_units: int = 0
    repeat_cost_usd: float = 0.0
    repeat_stopped: str | None = None
    repeat_skipped: int = 0
    repeat_model_mismatches: int = 0
    superseded_reviews: int = 0
    notes: list[str] = field(default_factory=list)

    def summary_lines(self) -> list[str]:
        lines = []
        if not self.agreement:
            lines.append("No reviewed judgments yet.")
        for a in self.agreement:
            lines.append(
                f"{a.question_id} ({a.qtype}): {_pct(a.pct)} agreement over {a.n} "
                f"(95% CI {_pct(_hundred(a.ci_low))}-{_pct(_hundred(a.ci_high))})"
            )
        if self.repeat is not None:
            lines.append(
                f"Repeatability: {self.repeat_units} units re-judged, cost ${self.repeat_cost_usd:.6f}"
                + (f"; stopped: {self.repeat_stopped}" if self.repeat_stopped else "")
            )
            for r in self.repeat:
                lines.append(f"  {r.question_id}: {r.rate * 100:.1f}% disagree over {r.n}, mean |dp| {r.mean_abs_diff:.3f}")
        lines.append(f"Report: {self.report_path}")
        return lines


# -- maths --------------------------------------------------------------------------------------


def wilson(k: int, n: int, z: float = Z95) -> tuple[float | None, float | None]:
    """Wilson score interval for k successes out of n (95% by default). (None, None) when n = 0."""
    if n == 0:
        return None, None
    p = k / n
    z2 = z * z
    denom = 1 + z2 / n
    center = (p + z2 / (2 * n)) / denom
    margin = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    return max(0.0, center - margin), min(1.0, center + margin)


def _decile(conf: float) -> int:
    return min(9, max(0, math.floor(conf * 10 + 1e-9)))


def _prob_diff(a: dict, b: dict) -> float:
    """Mean absolute probability difference between two answers to the same question."""
    if question_type(a) == "noul":
        return abs(float(a["noul"]) - float(b["noul"]))
    pa, pb = a.get("probabilities") or {}, b.get("probabilities") or {}
    keys = set(pa) | set(pb)
    if not keys:
        return 0.0
    return sum(abs(float(pa.get(k, 0.0)) - float(pb.get(k, 0.0))) for k in keys) / len(keys)


# -- markdown -----------------------------------------------------------------------------------


def md_cell(value: Any) -> str:
    """Text safe inside a markdown table cell (and heading).

    Line breaks become spaces; other control and invisible format characters (bidi overrides,
    zero-width) are dropped; backslash and | are backslash-escaped; &, < and > become entities so
    renderers that allow HTML show the text rather than run it.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    text = _LINE_BREAKS.sub(" ", str(value))
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf"))
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.replace("\\", "\\\\").replace("|", "\\|")


def _row(*cells: Any) -> str:
    return "| " + " | ".join(md_cell(c) for c in cells) + " |"


def _hundred(x: float | None) -> float | None:
    return None if x is None else x * 100


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1f}%"


# -- agreement and calibration ------------------------------------------------------------------

_REVIEWED_SQL = f"""
SELECT c.*, r.decision, r.corrected_answer
FROM ({judgments_sql(current_variants_only=False)}) c
JOIN reviews r ON r.review_id = (
    SELECT MAX(r2.review_id) FROM reviews r2
    WHERE r2.judgment_id = c.judgment_id AND r2.decision IN ('confirm', 'correct'))
ORDER BY c.question_id, c.judgment_id
"""


_SUPERSEDED_SQL = f"""
SELECT COUNT(DISTINCT r.judgment_id) FROM reviews r
WHERE r.decision IN ('confirm', 'correct')
  AND r.judgment_id NOT IN (SELECT judgment_id FROM ({judgments_sql(current_variants_only=False)}))
"""


def _agreement(conn: sqlite3.Connection) -> tuple[list[QuestionAgreement], list[CalibrationBucket], list[str], int]:
    per_q: dict[str, dict[str, Any]] = {}
    buckets: dict[int, list[tuple[float, bool]]] = defaultdict(list)
    packs: set[str] = set()
    invalid = 0
    for row in conn.execute(_REVIEWED_SQL):
        try:
            answer = json.loads(row["answer"])
            qtype = question_type(answer)
            corrected = json.loads(row["corrected_answer"]) if row["corrected_answer"] else None
            jev = jev_label(answer)
            human = human_label(answer, row["decision"], corrected)
            conf = confidence(answer, row["confidence"])
        except (AnswerError, ValueError, TypeError, KeyError):
            invalid += 1
            continue
        packs.add(row["pack_version"])
        agree = jev == human
        q = per_q.setdefault(row["question_id"], {"qtype": qtype, "n": 0, "agree": 0, "confusion": {}})
        q["n"] += 1
        q["agree"] += int(agree)
        if qtype == "choice":
            cell = q["confusion"].setdefault(str(jev), {})
            cell[str(human)] = cell.get(str(human), 0) + 1
        if conf is not None:
            buckets[_decile(conf)].append((conf, agree))

    agreement = []
    for qid, q in per_q.items():
        lo, hi = wilson(q["agree"], q["n"])
        agreement.append(
            QuestionAgreement(
                question_id=qid,
                qtype=q["qtype"],
                n=q["n"],
                agree=q["agree"],
                pct=100 * q["agree"] / q["n"],
                ci_low=lo,
                ci_high=hi,
                confusion=q["confusion"] if q["qtype"] == "choice" else None,
            )
        )
    calibration = [
        CalibrationBucket(
            lo=round(i / 10, 1),
            hi=round((i + 1) / 10, 1),
            n=len(items),
            agree=sum(a for _, a in items),
            mean_confidence=sum(c for c, _ in items) / len(items),
            pct=100 * sum(a for _, a in items) / len(items),
        )
        for i, items in sorted(buckets.items())
    ]
    return agreement, calibration, sorted(packs), invalid


# -- repeatability ------------------------------------------------------------------------------


def _repeat(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    report: EvalReport,
    *,
    n_units: int,
    requests_for: RequestsFor,
    call: Callable[..., JevResult],
    rng: random.Random,
) -> None:
    current: dict[tuple[str, str], dict[str, sqlite3.Row]] = defaultdict(dict)
    for row in conn.execute(judgments_sql(current_variants_only=True)):
        current[(row["unit_id"], row["element"])][row["question_id"]] = row
    units = sorted({unit for unit, _ in current})
    chosen = rng.sample(units, min(n_units, len(units)))
    provider, bucket, price = _judge_pricing(ws)
    guard = SpendGuard(conn, run_id, ws, "full")
    pairs: dict[str, list[tuple[bool, float]]] = defaultdict(list)
    report.repeat = []

    for unit in chosen:
        unit_ok = False
        elements = conn.execute(
            "SELECT * FROM elements WHERE unit_id = ? AND skipped_reason IS NULL ORDER BY element", (unit,)
        ).fetchall()
        for element in elements:
            stored = current.get((unit, element["element"]))
            if not stored:
                continue
            tokens = max(r["input_tokens"] or 0 for r in stored.values()) or DEFAULT_REQUEST_TOKENS
            for state, questions in requests_for(element):
                try:
                    cost_id = guard.reserve(bucket, tokens * price, stage="eval")
                except BudgetExceeded as e:
                    report.repeat_stopped = str(e)
                    _finish_repeat(report, pairs)
                    return
                try:
                    result = call(state, questions, provider=provider)
                except JevTransientError as e:
                    guard.release(cost_id)
                    record_failure(conn, run_id, "eval", str(e), "skipped", record=f"{unit}/{element['element']}")
                    report.repeat_skipped += 1
                    continue
                except JevFatalError as e:
                    guard.release(cost_id)
                    record_failure(conn, run_id, "eval", str(e), "halted", record=f"{unit}/{element['element']}")
                    raise UserError(f"Jev stopped the repeatability run: {e}") from e
                except BaseException:
                    guard.release(cost_id)
                    raise
                usd = result.input_tokens * price
                guard.commit(cost_id, result.input_tokens, "input_token", usd)
                report.repeat_cost_usd += usd
                unit_ok = True
                for qid, new in result.answers.items():
                    old_row = stored.get(qid)
                    if old_row is None:
                        continue
                    if result.model != old_row["model"]:
                        report.repeat_model_mismatches += 1  # a different model's answer isn't a repeat
                        continue
                    try:
                        old = json.loads(old_row["answer"])
                        pairs[qid].append((jev_label(old) != jev_label(new), _prob_diff(old, new)))
                    except (AnswerError, ValueError, TypeError, KeyError):
                        report.notes.append(f"repeat answer for {qid} on {unit} could not be compared")
        report.repeat_units += int(unit_ok)
    _finish_repeat(report, pairs)


def _judge_pricing(ws: Workspace) -> tuple[str, str, float]:
    """(provider for call_jev, budget bucket, USD per input token) from ws.providers["judge"]."""
    provider = ws.providers.get("judge")
    if not provider:
        raise UserError("--repeat needs providers.judge in workspace.yaml (e.g. typesafe)")
    bucket = bucket_for("judge", ws)  # EstimateConfigError (a UserError) for an unpriced provider
    return provider, bucket, PRICES[PROVIDER_PRICES[("judge", provider)]].usd


def _finish_repeat(report: EvalReport, pairs: dict[str, list[tuple[bool, float]]]) -> None:
    report.repeat = [
        RepeatStat(
            question_id=qid,
            n=len(items),
            disagreements=sum(d for d, _ in items),
            rate=sum(d for d, _ in items) / len(items),
            mean_abs_diff=sum(x for _, x in items) / len(items),
        )
        for qid, items in sorted(pairs.items())
    ]


# -- report -------------------------------------------------------------------------------------


def _markdown(report: EvalReport, ws: Workspace) -> str:
    out = [
        f"# Eval {md_cell(report.run_id)}",
        "",
        f"Workspace: {md_cell(ws.name)}. Written {utc_now()}.",
        f"Pack versions reviewed: {md_cell(', '.join(report.pack_versions) or 'none')}.",
        "",
        "## Agreement",
        "",
    ]
    if not report.agreement:
        out.append("No reviewed judgments yet. Review some with `adsaudit review`, then rerun eval.")
    else:
        out += [_row("Question", "Type", "n", "Agreement", "Wilson 95% CI"), "|---|---|---:|---:|---:|"]
        for a in report.agreement:
            ci = f"{_pct(_hundred(a.ci_low))}–{_pct(_hundred(a.ci_high))}"
            out.append(_row(a.question_id, a.qtype, a.n, _pct(a.pct), ci))
        out.append("")
        out.append("Choice: exact match. Noul: P(yes) ≥ 0.5. Score: level rounded half up.")
        out.append(
            "Counted: the latest confirm/correct review of each current judgment (content unchanged, newest "
            "pack and model), including variants the ad no longer shows."
        )
    if report.superseded_reviews:
        out += [
            "",
            f"{report.superseded_reviews} reviewed judgments were excluded because a newer judgment superseded "
            "them (the ad content, pack version or model changed since they were reviewed).",
        ]
    if report.invalid_reviews:
        out += ["", f"{report.invalid_reviews} reviews were skipped because their answer could not be read."]

    for a in report.agreement:
        if not a.confusion:
            continue
        humans = sorted({h for row in a.confusion.values() for h in row})
        out += ["", f"## Confusion: {md_cell(a.question_id)}", "", "Rows: Jev. Columns: reviewer.", ""]
        out.append(_row("Jev \\ reviewer", *humans))
        out.append("|---|" + "---:|" * len(humans))
        for jev in sorted(a.confusion):
            out.append(_row(jev, *(a.confusion[jev].get(h, 0) for h in humans)))

    out += ["", "## Calibration", ""]
    if not report.calibration:
        out.append("No reviewed judgments with a confidence yet.")
    else:
        out += [_row("Confidence", "n", "Mean confidence", "Agreement"), "|---|---:|---:|---:|"]
        for b in report.calibration:
            out.append(_row(f"{b.lo:.1f}–{b.hi:.1f}", b.n, f"{b.mean_confidence:.3f}", _pct(b.pct)))

    out.append("")
    if report.repeat is None:
        out.append("Repeatability: not run (use --repeat N --yes).")
    else:
        out += [
            "## Repeatability",
            "",
            f"{report.repeat_units} of {report.repeat_requested} requested units re-judged without the cache; "
            f"cost ${report.repeat_cost_usd:.6f}.",
        ]
        if report.repeat_skipped:
            out.append(f"{report.repeat_skipped} requests failed after retries and were skipped.")
        if report.repeat_model_mismatches:
            out.append(
                f"{report.repeat_model_mismatches} answers were not compared (model mismatch: the repeat came "
                "from a different model than the stored judgment)."
            )
        if report.repeat_stopped:
            out.append(f"Stopped early: {md_cell(report.repeat_stopped)}")
        if report.repeat:
            out += [
                "",
                "Mean abs. probability diff: mean over option keys of |p stored − p repeat| (noul: P(yes)).",
                "",
                _row("Question", "n", "Disagreement", "Mean abs. probability diff"),
                "|---|---:|---:|---:|",
            ]
            for r in report.repeat:
                out.append(_row(r.question_id, r.n, _pct(r.rate * 100), f"{r.mean_abs_diff:.3f}"))
    for note in report.notes:
        out.append(f"- {md_cell(note)}")
    return "\n".join(out) + "\n"


def _default_root(conn: sqlite3.Connection) -> Path:
    file = conn.execute("PRAGMA database_list").fetchone()[2]
    if not file:
        raise UserError("eval needs ws_root for an in-memory database")
    return Path(file).parent


def run_eval(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    *,
    repeat: int = 0,
    confirm: bool = False,
    ws_root: Path | str | None = None,
    requests_for: RequestsFor | None = None,
    call: Callable[..., JevResult] = call_jev,
    seed: int | None = None,
) -> EvalReport:
    """Measure agreement and calibration from reviews, optionally repeatability; write the report.

    run_id: the eval run (kind 'eval'), which repeat costs and failures are recorded under.
    repeat: units to re-judge (0 = skip). Needs confirm=True (the CLI's --yes) and requests_for,
      which builds the judge stage's requests for an element row (T3's request builder).
    call: the uncached Jev call (call_jev); tests pass a fake.
    ws_root: the workspace folder; defaults to the database file's folder.
    """
    if not _RUN_ID.match(run_id) or ".." in run_id:
        raise UserError(f"invalid run id {run_id!r}")
    if isinstance(repeat, bool) or not isinstance(repeat, int) or repeat < 0:
        raise UserError(f"--repeat must be a whole number of units >= 0, got {repeat!r}")
    if repeat and not confirm:
        raise UserError(
            f"--repeat {repeat} calls Jev again for real (bypassing the cache) and costs money; add --yes to go ahead"
        )
    if repeat and requests_for is None:
        raise UserError("--repeat needs the question packs to rebuild Jev requests; none were given")
    if repeat:
        _judge_pricing(ws)  # fail on a missing or unpriced judge provider before any work
    root = Path(ws_root) if ws_root is not None else _default_root(conn)

    agreement, calibration, packs, invalid = _agreement(conn)
    report = EvalReport(
        run_id=run_id,
        report_path=root / "reports" / f"eval-{run_id}.md",
        agreement=agreement,
        calibration=calibration,
        pack_versions=packs,
        invalid_reviews=invalid,
        repeat_requested=repeat,
        superseded_reviews=conn.execute(_SUPERSEDED_SQL).fetchone()[0],
    )
    if repeat:
        _repeat(
            conn, ws, run_id, report,
            n_units=repeat, requests_for=requests_for, call=call, rng=random.Random(seed),
        )
    report.report_path.parent.mkdir(parents=True, exist_ok=True)
    report.report_path.write_text(_markdown(report, ws), encoding="utf-8")
    return report
