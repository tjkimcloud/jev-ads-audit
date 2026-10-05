"""judge: ask Jev the question packs' questions about every pending element and store the answers.

Pending: an element (one `elements` row with a `payload_sha256` and no `skipped_reason`; others
count as skipped) is pending when some question
the packs ask about it has no *current* judgment: one with the current `pack_version`, the
provider's pinned model, and `state_sha256` equal to the element's `payload_sha256`. A changed
payload or a changed pack therefore gets new judgments; old ones stay as history. A pending
element re-sends all its requests; unchanged ones come back from the disk cache for free.

Per request (one element, all its questions; see adsaudit.packs.build_requests):
  1. Reserve its estimated cost with the spend guard (stops cleanly at the workspace's per-run
     Jev cap; nothing is sent past it). Reservations are atomic across threads and processes.
  2. Wait for the rate limiter (RATE_PER_SECOND, below Jev's 40/s) and call Jev through
     `cached_call` with the workspace cache. Calls run on a thread pool; all database work
     stays on the calling thread.
  3. Commit the reservation at the real cost (input tokens x the published price), or release
     it on a cache hit or failure, in the same transaction that stores one `judgments` row per
     question. The request's cost is split evenly across its questions; `input_tokens` on each
     row is the whole request's (sum `cost_usd`, not `input_tokens`).

Answers: `answer` is Jev's answer object minus `probabilities`; `probabilities` holds the full
distribution (for a noul, {"yes": p, "no": 1 - p}). `confidence` is Jev's confidence for choice
and score, and max(p, 1 - p) for a noul. `routed_to` is 'human' when the question has a
`review_threshold` and the answer falls below it (confidence for choice/score, |p - 0.5| for a
noul).

Errors: JevTransientError -> a 'skipped' failure for that element, and the rest continue (it
stays pending for the next run). JevFatalError -> a 'halted' failure, every worker stops, the run
is marked failed, and UserError is raised. The spend cap -> a 'halted' failure and the report's
`stopped = "budget"`; the run status is left to the caller. A row that can't be turned into a
request -> a 'skipped' failure. Failure messages never quote ad text.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adsaudit.cache import DiskCache
from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.errors import UserError
from adsaudit.judge.client import (
    PROVIDERS,
    JevFatalError,
    JevResult,
    JevTransientError,
    cached_call,
    resolve_provider,
)
from adsaudit.ops.failures import record_failure
from adsaudit.ops.manifest import finish_run, utc_now
from adsaudit.ops.prices import PRICES, PROVIDER_PRICES
from adsaudit.ops.spend_guard import BudgetExceeded, SpendGuard, bucket_for
from adsaudit.packs import (
    HOOK_CANDIDATE_ID,
    JevRequest,
    Question,
    RequestBuildError,
    ResolvedPacks,
    build_requests,
    load_packs,
)
from adsaudit.paths import WorkspacePaths

STAGE = "judge"
RATE_PER_SECOND = 35  # Jev allows 40
JEV_MAX_RETRIES = 4
CHARS_PER_TOKEN = 3  # conservative: request JSON runs nearer 4 characters per token
CACHE_NAMESPACE = "jev"
TOKEN_UNIT = "input_token"


@dataclass
class JudgeReport:
    pack_version: str
    model: str
    dry_run: bool = False
    units: int = 0  # units with pending work (after `limit`)
    elements_pending: int = 0
    elements_skipped: int = 0  # elements with a skipped_reason, in those units
    requests: int = 0  # planned requests (a two-step hook counts 2)
    est_input_tokens: int = 0
    est_usd: float = 0.0
    calls: int = 0  # paid calls (cache misses)
    cache_hits: int = 0
    judgments: int = 0  # rows inserted
    routed_to_human: int = 0
    failed: int = 0  # elements skipped by an error this run
    cost_usd: float = 0.0
    stopped: str | None = None  # "budget" | "fatal"
    message: str | None = None
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> str:
        head = (
            f"judge ({self.pack_version}, {self.model}): {self.requests} requests for {self.units} units, "
            f"{self.elements_pending} elements ({self.elements_skipped} skipped)"
        )
        if self.dry_run:
            return f"{head}; about {self.est_input_tokens:,} input tokens, ~${self.est_usd:.4f} [dry run, no calls]"
        tail = (
            f"; {self.calls} calls, {self.cache_hits} cache hits, {self.judgments} judgments, "
            f"{self.routed_to_human} routed to review, {self.failed} failed, ${self.cost_usd:.4f}"
        )
        stop = f"; stopped: {self.stopped} ({self.message})" if self.stopped else ""
        return head + tail + stop


class TokenBucket:
    """Spaces calls at most `rate` per second across threads (no bursts)."""

    def __init__(
        self,
        rate: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not rate > 0:
            raise ValueError(f"rate must be > 0, got {rate!r}")
        self._interval = 1.0 / rate
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = None

    def acquire(self) -> None:
        with self._lock:
            now = self._clock()
            slot = now if self._next is None else max(now, self._next)
            self._next = slot + self._interval
        wait_s = slot - now
        if wait_s > 0:
            self._sleep(wait_s)


def estimate_tokens(state: Any, questions: dict) -> int:
    """A deliberately high estimate of a request's input tokens, from its JSON size."""
    body = json.dumps({"model": "jev-1.13.0", "state": state, "questions": questions})
    return math.ceil(len(body) / CHARS_PER_TOKEN)


class _Stopped(Exception):
    """A queued call saw the stop signal before sending."""


@dataclass
class _Item:
    unit_id: str
    element: str
    requests: list[JevRequest]


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _parse_answer(qtype: str, answer: dict) -> tuple[dict, Any, float | None]:
    """(answer without probabilities, probabilities, confidence) for storage."""
    stored = {k: v for k, v in answer.items() if k != "probabilities"}
    if qtype == "noul":
        p = _num(answer.get("noul"))
        if p is None:
            return stored, None, None
        return stored, {"yes": p, "no": 1 - p}, max(p, 1 - p)
    return stored, answer.get("probabilities"), _num(answer.get("confidence"))


def _below_threshold(question: Question, answer: dict, confidence: float | None) -> bool:
    if question.review_threshold is None:
        return False
    if question.type == "noul":
        p = _num(answer.get("noul"))
        return p is not None and abs(p - 0.5) < question.review_threshold
    return confidence is not None and confidence < question.review_threshold


def _record(req: JevRequest | _Item) -> str:
    return f"{req.unit_id}/{req.element}"


def _plan(
    conn: sqlite3.Connection, resolved: ResolvedPacks, models: frozenset[str], limit: int | None, report: JudgeReport
) -> tuple[list[_Item], list[tuple[str, str]]]:
    """Pending items and unusable rows ((record, error)), for the first `limit` units with work."""
    marks = ",".join("?" * len(models))
    done: dict[tuple[str, str], set[str]] = {}
    for r in conn.execute(
        "SELECT j.unit_id, j.element, j.question_id FROM judgments j JOIN elements e "
        "ON e.unit_id = j.unit_id AND e.element = j.element AND e.payload_sha256 = j.state_sha256 "
        f"WHERE j.pack_version = ? AND j.model IN ({marks})",
        (resolved.pack_version, *sorted(models)),
    ):
        done.setdefault((r["unit_id"], r["element"]), set()).add(r["question_id"])

    columns = {r["name"] for r in conn.execute("PRAGMA table_info(elements)")}
    facts = ", facts" if "facts" in columns else ""  # migration 0003 adds it
    rows = conn.execute(
        f"SELECT unit_id, element, payload, candidates, skipped_reason, payload_sha256{facts} "
        "FROM elements ORDER BY unit_id, element"
    ).fetchall()
    by_unit: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_unit.setdefault(row["unit_id"], []).append(row)

    items: list[_Item] = []
    broken: list[tuple[str, str]] = []
    for unit_id, unit_rows in by_unit.items():
        if limit is not None and report.units >= limit:
            break
        unit_items, unit_broken, skipped = [], [], 0
        for row in unit_rows:
            if row["skipped_reason"] or row["payload_sha256"] is None:
                skipped += 1  # nothing to judge, or no hash to tie a judgment to
                continue
            try:
                requests = build_requests(row, resolved)
            except RequestBuildError as exc:
                unit_broken.append((f"{unit_id}/{row['element']}", str(exc)))
                continue
            wanted = {qid for req in requests for qid in req.questions}
            if wanted and not wanted <= done.get((unit_id, row["element"]), set()):
                unit_items.append(_Item(unit_id, row["element"], requests))
        if unit_items or unit_broken:
            report.units += 1
            report.elements_skipped += skipped
            items += unit_items
            broken += unit_broken
    report.elements_pending = len(items)
    report.requests = sum(len(item.requests) for item in items)
    return items, broken


def _dry_run_tokens(items: list[_Item]) -> int:
    total = 0
    for item in items:
        for req in item.requests:
            if req.needs_hook_choice:
                longest = max(req.candidates, key=lambda k: len(req.candidates[k]))
                req = req.with_hook_choice(longest)
            total += estimate_tokens(req.state, req.jev_questions())
    return total


def _check_args(mode: str, concurrency: int, limit: int | None) -> None:
    if mode not in ("pilot", "full"):
        raise ValueError(f"mode must be 'pilot' or 'full', got {mode!r}")
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1:
        raise ValueError(f"concurrency must be an int >= 1, got {concurrency!r}")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
        raise ValueError(f"limit must be None or an int >= 1, got {limit!r}")


def judge(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    *,
    ws_root: Path,
    mode: str,
    concurrency: int = 8,
    limit: int | None = None,
    dry_run: bool = False,
    resolved: ResolvedPacks | None = None,
) -> JudgeReport:
    """Judge every pending element of the workspace. See the module docstring for the rules.

    ws_root:   the workspace folder (the Jev cache lives in its cache/ directory).
    mode:      "pilot" or "full", passed to the spend guard.
    limit:     judge at most this many units (creative units with pending work, in unit_id order).
    dry_run:   plan and estimate only: no calls, no database writes.
    resolved:  packs to use; defaults to load_packs(ws.packs).
    Must not be called inside an open transaction (it opens its own).
    """
    _check_args(mode, concurrency, limit)
    if resolved is None:
        resolved = load_packs(ws.packs)
    budget_bucket = bucket_for(STAGE, ws)  # EstimateConfigError (a UserError) if unset or unpriced
    provider_name = ws.providers[STAGE]
    try:
        provider = resolve_provider(provider_name)
    except JevFatalError as exc:
        raise UserError(f"providers.judge: {exc}") from None
    price = PRICES[PROVIDER_PRICES[(STAGE, provider_name)]].usd
    models = PROVIDERS[provider]["accepted_models"]
    report = JudgeReport(pack_version=resolved.pack_version, model=PROVIDERS[provider]["model"], dry_run=dry_run)

    items, broken = _plan(conn, resolved, models, limit, report)
    if dry_run:
        report.failed = len(broken)
        report.est_input_tokens = _dry_run_tokens(items)
        report.est_usd = report.est_input_tokens * price
        return report

    for record, error in broken:
        record_failure(conn, run_id, STAGE, error, "skipped", record=record)
        report.failed += 1
    if not items:
        return report

    run = _Run(conn, ws, run_id, mode, resolved, report, provider, price, budget_bucket, Path(ws_root), concurrency)
    run.execute(items)
    report.warnings = list(run.guard.warnings)
    return report


class _Run:
    """One judge pass: dispatch on the calling thread, Jev calls on the pool."""

    def __init__(self, conn, ws, run_id, mode, resolved, report, provider, price, bucket, ws_root, concurrency):
        self.conn = conn
        self.run_id = run_id
        self.report = report
        self.provider = provider
        self.price = price
        self.bucket = bucket
        self.concurrency = concurrency
        self.guard = SpendGuard(conn, run_id, ws, mode)
        self.cache = DiskCache(WorkspacePaths(ws_root).cache, CACHE_NAMESPACE)
        self.limiter = TokenBucket(RATE_PER_SECOND)
        self.stop = threading.Event()
        self.queue: deque[JevRequest] = deque()
        self.follow_ups: dict[tuple[str, str], JevRequest] = {}
        self.fatal: tuple[JevRequest, JevFatalError] | None = None
        self.unexpected: BaseException | None = None

    # Runs on pool threads: no database access here.
    def _call(self, req: JevRequest) -> tuple[JevResult, bool]:
        if self.stop.is_set():
            raise _Stopped
        self.limiter.acquire()
        if self.stop.is_set():
            raise _Stopped
        return cached_call(
            self.cache, req.state, req.jev_questions(), provider=self.provider, max_retries=JEV_MAX_RETRIES
        )

    def execute(self, items: list[_Item]) -> None:
        for item in items:
            self.queue.append(item.requests[0])
            if len(item.requests) > 1:
                self.follow_ups[(item.unit_id, item.element)] = item.requests[1]
        in_flight: dict[Future, tuple[JevRequest, int]] = {}
        with ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="jev") as pool:
            try:
                while True:
                    while self.queue and len(in_flight) < self.concurrency and not self.stop.is_set():
                        req = self.queue.popleft()
                        usd = estimate_tokens(req.state, req.jev_questions()) * self.price
                        try:
                            cost_id = self.guard.reserve(self.bucket, usd, STAGE)
                        except BudgetExceeded as exc:
                            self._budget_stop(exc)
                            break
                        in_flight[pool.submit(self._call, req)] = (req, cost_id)
                    if not in_flight:
                        break
                    finished, _ = wait(in_flight, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        req, cost_id = in_flight.pop(fut)
                        self._finish(fut, req, cost_id)
            except BaseException:
                self.stop.set()
                wait(in_flight)
                for req, cost_id in in_flight.values():
                    try:
                        self.guard.release(cost_id)
                    except (sqlite3.Error, ValueError):
                        pass  # the original error matters more
                raise
        if self.unexpected is not None:
            raise self.unexpected
        if self.fatal is not None:
            req, exc = self.fatal
            self.report.stopped = "fatal"
            self.report.message = str(exc)
            with transaction(self.conn):
                record_failure(self.conn, self.run_id, STAGE, str(exc), "halted", record=_record(req))
                finish_run(self.conn, self.run_id, "failed")
            raise UserError(f"Jev error stopped the judge stage; run {self.run_id} marked failed. {exc}") from exc

    def _budget_stop(self, exc: BudgetExceeded) -> None:
        self.stop.set()
        self.report.stopped = "budget"
        self.report.message = str(exc)
        record_failure(self.conn, self.run_id, STAGE, str(exc), "halted")

    def _finish(self, fut: Future, req: JevRequest, cost_id: int) -> None:
        try:
            result, hit = fut.result()
        except _Stopped:
            self.guard.release(cost_id)
            return
        except JevFatalError as exc:
            self.guard.release(cost_id)
            if self.fatal is None:
                self.fatal = (req, exc)
            self.stop.set()
            return
        except JevTransientError as exc:
            with transaction(self.conn):
                self.guard.release(cost_id)
                record_failure(self.conn, self.run_id, STAGE, str(exc), "skipped", record=_record(req), attempts=JEV_MAX_RETRIES)
            self.report.failed += 1
            self.follow_ups.pop((req.unit_id, req.element), None)
            return
        except Exception as exc:  # a bug, or a local failure such as the cache: stop everything
            self.guard.release(cost_id)
            if self.unexpected is None:
                self.unexpected = exc
            self.stop.set()
            return
        self._store(req, result, hit, cost_id)
        if req.kind == "hook_candidate":
            self._queue_follow_up(req, result)

    def _store(self, req: JevRequest, result: JevResult, hit: bool, cost_id: int) -> None:
        cost = 0.0 if hit else result.input_tokens * self.price
        share = cost / len(req.questions)
        at = utc_now()
        with transaction(self.conn):
            if hit:
                self.guard.release(cost_id)
            else:
                self.guard.commit(cost_id, result.input_tokens, TOKEN_UNIT, cost)
            for qid, question in req.questions.items():
                raw = result.answers[qid]
                answer, probabilities, confidence = _parse_answer(question.type, raw)
                routed = "human" if _below_threshold(question, raw, confidence) else "none"
                cur = self.conn.execute(
                    "INSERT INTO judgments (unit_id, element, question_id, pack, pack_version, model, answer, "
                    "probabilities, confidence, state_sha256, input_tokens, cost_usd, latency_ms, cache_hit, "
                    "routed_to, run_id, at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (unit_id, element, question_id, pack_version, model, state_sha256) DO NOTHING",
                    (
                        req.unit_id, req.element, qid, question.pack, self.report.pack_version, result.model,
                        json.dumps(answer), json.dumps(probabilities) if probabilities is not None else None,
                        confidence, req.state_sha256, result.input_tokens, share, result.latency_ms, int(hit),
                        routed, self.run_id, at,
                    ),
                )
                if cur.rowcount == 1:
                    self.report.judgments += 1
                    self.report.routed_to_human += routed == "human"
        if hit:
            self.report.cache_hits += 1
        else:
            self.report.calls += 1
            self.report.cost_usd += cost

    def _queue_follow_up(self, req: JevRequest, result: JevResult) -> None:
        follow_up = self.follow_ups.pop((req.unit_id, req.element), None)
        if follow_up is None:
            return
        choice = result.answers[HOOK_CANDIDATE_ID].get("choice")
        try:
            self.queue.appendleft(follow_up.with_hook_choice(choice))
        except RequestBuildError as exc:
            record_failure(self.conn, self.run_id, STAGE, str(exc), "skipped", record=_record(req))
            self.report.failed += 1
