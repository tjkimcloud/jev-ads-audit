"""judge: ask Jev the question packs' questions about every pending element and store the answers.

Pending: an element of a *current* variant (the `current_variants` view), with a
`payload_sha256` and no `skipped_reason` (others count as skipped), is pending when some question
the packs ask about it has no *current* judgment: one with the current `pack_version`, the
provider's pinned model, and `state_sha256` equal to the element's `payload_sha256`. A changed
payload or a changed pack therefore gets new judgments; old ones stay as history. A pending
element re-sends all its requests; unchanged ones come back from the disk cache for free.

Per request (one element, all its questions; see adsaudit.packs.build_requests), on the calling
thread:
  1. Look the request up in the workspace's Jev cache. A hit is stored straight away: no
     reservation, no rate limit, no thread. So a fully cached rerun is instant and never blocked
     by the spend cap.
  2. A miss reserves `reservation_tokens` (the token fit x 1.5) x the published price with the
     spend guard, which stops cleanly at the workspace's per-run Jev cap. Reservations are
     atomic across threads and processes.
  3. The miss goes to the thread pool, which waits for the rate limiter (RATE_PER_SECOND, below
     Jev's 40/s) and calls Jev. All database work stays on the calling thread.
  4. The reservation is committed at the real cost (input tokens x price), or released on a
     cache hit or a failure, in the same transaction that stores one `judgments` row per
     question. The cost is split evenly across the request's questions; `input_tokens` on each
     row is the whole request's (sum `cost_usd`, not `input_tokens`).
If anything goes wrong after a call returns (storing fails, Ctrl-C), the reservation is still
settled: a paid call's cost is committed (the money was spent), anything else is released, so no
pending reservation is left behind.

Answers: `answer` is Jev's answer object minus `probabilities` and a score's `legend` (the legend
repeats the pack's level texts); `probabilities` holds the full distribution (for a noul,
{"yes": p, "no": 1 - p}). `confidence` is Jev's confidence for choice and score, and
max(p, 1 - p) for a noul. `routed_to` is 'human' when the question has a `review_threshold` and
the answer falls below it (confidence for choice/score, |p - 0.5| for a noul).

Two-step hooks: a `hook_candidate` answer that isn't one of the row's candidate keys is never
stored. From the cache, the request is asked again once, bypassing the cache; from a fresh call,
it is a 'skipped' failure (the element stays pending).

Errors: JevTransientError -> a 'skipped' failure for that element, and the rest continue (it
stays pending for the next run). JevFatalError -> a 'halted' failure, pending calls are
cancelled, calls waiting to retry stop at once, the run is marked failed, and UserError is
raised. The spend cap -> a 'halted' failure naming the request that didn't fit, and the report's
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
from concurrent.futures import FIRST_COMPLETED, CancelledError, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from adsaudit.cache import DiskCache, cache_key
from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.errors import UserError
from adsaudit.judge import client as jev_client
from adsaudit.judge.client import (
    PROVIDERS,
    JevFatalError,
    JevResult,
    JevTransientError,
    JevValidationError,
    cached_call,
    call_jev,
    resolve_provider,
)
from adsaudit.judge.images import image_refs, load_assets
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
BACKOFF_SCALE = 1.0  # multiplies the client's retry backoff; tests set 0
RESERVATION_FACTOR = 1.5
CACHE_NAMESPACE = "jev"
TOKEN_UNIT = "input_token"


@dataclass(frozen=True)
class TokenFit:
    """tokens ~= base + per_state_char * state_chars + per_question_char * question_chars, where the
    chars are len(json.dumps(...)) of the request's state and questions.

    Fitted by non-negative least squares to 15 billed requests (jev-1.13.0, TypeSafe), kept in
    tests/fixtures/jev_token_points.json:
      - 13 live requests from a pilot run on the synthetic Acme ads (2026-10-06, core@2 pack:
        hook, body, offer, whole and subject requests of 3-19 questions, 600-3,300 tokens), each
        rebuilt exactly to measure its sizes.
      - 2 earlier checks (3 short questions = 508 tokens; 22 short questions with ~150 chars of
        copy = 912 tokens) whose question sizes weren't recorded and are assumed (~170 and ~100
        chars per question).
    Instruction and option text is billed at about 4.4 characters per token (the earlier
    "per question, not per character" reading was wrong: it underestimated real packs ~3x). A
    per-question term fitted to zero once characters were counted, so it is left out.
    Error on the 15 points: underestimates by at most 4.2%, overestimates by at most 22% (the
    short subject request). Uncertainty: the questions come from one pack, so the question-size
    term rests on five distinct question sets; ad copy in the data is short (under ~200 chars),
    so long copy is extrapolated. Reservations add RESERVATION_FACTOR on top, every commit records
    the real billed tokens, and the spend guard warns when a call exceeds its reservation. Re-fit
    when the pilot adds points (tests assert the fit stays within 10% under every point).

    Images (experimental Jev feature) cost tokens in proportion to their pixels. Two live
    measurements (2026-10-22): a 400x300 test image ~230 tokens (~1,900/MP) and 28 real ad
    images, mostly 1200x1200 / 1200x627, ~2,500 tokens each above their text (~1,850/MP).
    per_megapixel = 2,000 sits just above both; refit as more image calls are billed.
    """

    base: float = 343.1
    per_state_char: float = 0.3023
    per_question_char: float = 0.2265
    per_megapixel: float = 2000.0  # see docstring

    def from_sizes(self, state_chars: int, questions_chars: int, image_pixels: int = 0) -> float:
        return (
            self.base + self.per_state_char * state_chars + self.per_question_char * questions_chars
            + self.per_megapixel * image_pixels / 1_000_000
        )

    def tokens(self, state: Any, questions: dict, image_pixels: int = 0) -> float:
        return self.from_sizes(len(json.dumps(state)), len(json.dumps(questions)), image_pixels)

    def describe(self) -> str:
        return (
            f"tokens ~= {self.base:g} + {self.per_state_char:g}/state char + {self.per_question_char:g}/question char "
            "(NNLS fit to 15 billed requests: -4% to +22%)"
        )


TOKEN_FIT = TokenFit()


MAX_IMAGE_PIXELS = 2_458_624  # Jev's per-image limit; used when an image's size isn't known yet


def estimate_tokens(state: Any, questions: dict, image_pixels: int = 0) -> int:
    """The fitted input-token estimate for one request (see TokenFit)."""
    return math.ceil(TOKEN_FIT.tokens(state, questions, image_pixels))


def estimate_image_tokens(pixels: int) -> int:
    """The token estimate for attached images totalling `pixels`."""
    return math.ceil(TOKEN_FIT.per_megapixel * pixels / 1_000_000)


def reservation_tokens(state: Any, questions: dict, image_pixels: int = 0) -> int:
    """Tokens reserved with the spend guard before a call: the fit x RESERVATION_FACTOR."""
    return math.ceil(TOKEN_FIT.tokens(state, questions, image_pixels) * RESERVATION_FACTOR)


@dataclass
class JudgeReport:
    pack_version: str
    model: str
    dry_run: bool = False
    token_fit: str = field(default_factory=TOKEN_FIT.describe)
    units: int = 0  # units with pending work (after `limit`)
    elements_pending: int = 0
    elements_skipped: int = 0  # elements with a skipped_reason or no payload hash, in those units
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
            return (
                f"{head}; about {self.est_input_tokens:,} input tokens, ~${self.est_usd:.4f} before cache hits "
                f"[dry run, no calls]. Estimate: {self.token_fit}"
            )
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


class _Stopped(Exception):
    """A call saw the stop signal before sending, or while waiting to retry."""


@dataclass
class _Item:
    unit_id: str
    element: str
    requests: list[JevRequest]


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


_NOT_STORED = ("probabilities", "legend")


def _parse_answer(qtype: str, answer: dict) -> tuple[dict, Any, float | None]:
    """(answer without probabilities or legend, probabilities, confidence) for storage."""
    stored = {k: v for k, v in answer.items() if k not in _NOT_STORED}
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

    rows = conn.execute(
        "SELECT e.unit_id, e.element, e.payload, e.candidates, e.skipped_reason, e.payload_sha256, e.facts "
        "FROM elements e JOIN current_variants v ON v.variant_id = e.variant_id "
        "ORDER BY e.unit_id, e.element"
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
            # Image sizes aren't loaded in a dry run: assume the largest image Jev accepts.
            total += estimate_tokens(req.state, req.jev_questions(), len(image_refs(req.state)) * MAX_IMAGE_PIXELS)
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
    dry_run:   plan and estimate only (fitted tokens, before cache hits): no calls, no writes.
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

    run = _Run(conn, ws, run_id, mode, report, provider, price, budget_bucket, Path(ws_root), concurrency)
    try:
        run.execute(items)
    finally:
        report.warnings = list(run.guard.warnings)
    return report


class _Run:
    """One judge pass: cache lookups and dispatch on the calling thread, Jev calls on the pool."""

    def __init__(self, conn, ws, run_id, mode, report, provider, price, bucket, ws_root, concurrency):
        self.conn = conn
        self.run_id = run_id
        self.report = report
        self.provider = provider
        self.model = PROVIDERS[provider]["model"]
        self.price = price
        self.bucket = bucket
        self.concurrency = concurrency
        self.guard = SpendGuard(conn, run_id, ws, mode)
        self.cache = DiskCache(WorkspacePaths(ws_root).cache, CACHE_NAMESPACE)
        self.ws_root = Path(ws_root)
        self._asset_memo: dict[str, dict] = {}
        self.limiter = TokenBucket(RATE_PER_SECOND)
        self.stop = threading.Event()
        self.queue: deque[JevRequest] = deque()
        self.follow_ups: dict[tuple[str, str], JevRequest] = {}
        self.bypass: set[tuple[str, str, str]] = set()  # requests to re-ask without the cache
        self.in_flight: dict[Future, tuple[JevRequest, int]] = {}
        self.fatal: tuple[JevRequest, JevFatalError] | None = None
        self.unexpected: BaseException | None = None

    # --- cache (calling thread) -----------------------------------------------------------------

    def _assets(self, req: JevRequest) -> dict:
        """The prepared images a request references (memoised). Raises JevValidationError."""
        refs = image_refs(req.state)
        if not refs:
            return {}
        key = "|".join(refs)
        if key not in self._asset_memo:
            try:
                self._asset_memo[key] = load_assets(self.ws_root, req.state)
            except JevValidationError as exc:
                raise JevValidationError(f"prepared image unusable ({exc}); rerun the media stage") from None
        return self._asset_memo[key]

    def _cache_key(self, req: JevRequest) -> str | None:
        # The same key cached_call uses, so lookups and writes always agree.
        try:
            assets = self._assets(req)
        except JevValidationError:
            return None
        try:
            if assets:
                return cache_key("jev", jev_client.CACHE_SCHEMA, self.model, req.state, req.jev_questions(),
                                 jev_client._asset_fingerprint(assets))
            return cache_key("jev", jev_client.CACHE_SCHEMA, self.model, req.state, req.jev_questions())
        except ValueError:
            return None  # not plain JSON: the call itself will fail validation

    def _lookup(self, req: JevRequest) -> JevResult | None:
        key = self._cache_key(req)
        stored = self.cache.get(key) if key is not None else None
        if stored is None:
            return None
        cached = jev_client._usable_cache_entry(stored, self.provider, req.jev_questions())
        return replace(cached, attempts=0, latency_ms=0) if cached is not None else None

    # --- pool threads: no database access ----------------------------------------------------

    def _backoff(self, seconds: float) -> None:
        """The client's retry sleep, cut short when the run stops."""
        if self.stop.wait(seconds * BACKOFF_SCALE):
            raise _Stopped

    def _call(self, req: JevRequest, bypass: bool) -> tuple[JevResult, bool]:
        if self.stop.is_set():
            raise _Stopped
        self.limiter.acquire()
        if self.stop.is_set():
            raise _Stopped
        questions = req.jev_questions()
        kwargs = {"provider": self.provider, "max_retries": JEV_MAX_RETRIES, "sleep": self._backoff}
        assets = self._assets(req)
        if assets:
            kwargs["assets"] = assets
        if not bypass:
            return cached_call(self.cache, req.state, questions, **kwargs)
        result = call_jev(req.state, questions, **kwargs)
        key = self._cache_key(req)
        if key is not None:
            try:
                self.cache.put(key, asdict(result))  # replace the entry that was wrong
            except OSError:
                pass
        return result, False

    # --- dispatch (calling thread) -----------------------------------------------------------

    def execute(self, items: list[_Item]) -> None:
        for item in items:
            self.queue.append(item.requests[0])
            if len(item.requests) > 1:
                self.follow_ups[(item.unit_id, item.element)] = item.requests[1]
        with ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="jev") as pool:
            try:
                while True:
                    self._dispatch(pool)
                    if not self.in_flight:
                        break
                    finished, _ = wait(self.in_flight, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        req, cost_id = self.in_flight.pop(fut)
                        self._finish(fut, req, cost_id)
            except BaseException:
                self._abort()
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

    @staticmethod
    def _bypass_key(req: JevRequest) -> tuple[str, str, str]:
        return (req.unit_id, req.element, req.kind)

    def _dispatch(self, pool: ThreadPoolExecutor) -> None:
        """Answer cache hits at once; send misses to the pool while there's room and budget."""
        while self.queue and not self.stop.is_set():
            req = self.queue[0]
            bypass = self._bypass_key(req) in self.bypass
            if not bypass:
                cached = self._lookup(req)
                if cached is not None:
                    self.queue.popleft()
                    self._handle(req, cached, True, None)
                    continue
            if len(self.in_flight) >= self.concurrency:
                return
            try:
                pixels = sum(a.width * a.height for a in self._assets(req).values())
            except JevValidationError as exc:
                self.queue.popleft()
                self.report.failed += 1
                record_failure(self.conn, self.run_id, STAGE, str(exc), "skipped", record=_record(req))
                continue
            usd = reservation_tokens(req.state, req.jev_questions(), pixels) * self.price
            try:
                cost_id = self.guard.reserve(self.bucket, usd, STAGE)
            except BudgetExceeded as exc:
                self._budget_stop(exc, req)
                return
            self.queue.popleft()
            self.in_flight[pool.submit(self._call, req, bypass)] = (req, cost_id)

    def _budget_stop(self, exc: BudgetExceeded, req: JevRequest) -> None:
        self.stop.set()
        self.report.stopped = "budget"
        self.report.message = str(exc)
        record_failure(self.conn, self.run_id, STAGE, str(exc), "halted", record=_record(req))

    def _finish(self, fut: Future, req: JevRequest, cost_id: int) -> None:
        try:
            result, hit = fut.result()
        except (_Stopped, CancelledError):
            self.guard.release(cost_id)
            return
        except JevFatalError as exc:
            self.guard.release(cost_id)
            if self.fatal is None:
                self.fatal = (req, exc)
            self.stop.set()
            for other in self.in_flight:
                other.cancel()  # those not started yet never send
            return
        except JevTransientError as exc:
            with transaction(self.conn):
                self.guard.release(cost_id)
                record_failure(
                    self.conn, self.run_id, STAGE, str(exc), "skipped", record=_record(req), attempts=JEV_MAX_RETRIES
                )
            self.report.failed += 1
            self.follow_ups.pop((req.unit_id, req.element), None)
            return
        except Exception as exc:  # a bug, or a local failure such as the cache: stop everything
            self.guard.release(cost_id)
            if self.unexpected is None:
                self.unexpected = exc
            self.stop.set()
            return
        try:
            self._handle(req, result, hit, cost_id)
        except BaseException:
            self._settle_quietly(cost_id, result, hit)
            raise

    # --- settling reservations ---------------------------------------------------------------

    def _settle(self, cost_id: int | None, result: JevResult, hit: bool) -> float:
        """Commit a paid call's real cost, or release the reservation of a cache hit. Returns the cost."""
        if cost_id is None:
            return 0.0
        if hit:
            self.guard.release(cost_id)
            return 0.0
        cost = result.input_tokens * self.price
        self.guard.commit(cost_id, result.input_tokens, TOKEN_UNIT, cost)
        return cost

    def _settle_quietly(self, cost_id: int | None, result: JevResult, hit: bool) -> None:
        try:
            self._settle(cost_id, result, hit)
        except (sqlite3.Error, ValueError):
            pass  # already settled, or the database is failing: the original error matters more

    def _abort(self) -> None:
        """On an error or Ctrl-C: stop, then settle every reservation still in flight."""
        self.stop.set()
        for fut in self.in_flight:
            fut.cancel()
        wait(list(self.in_flight))
        for fut, (req, cost_id) in list(self.in_flight.items()):
            try:
                if fut.cancelled() or fut.exception() is not None:
                    self.guard.release(cost_id)
                else:
                    result, hit = fut.result()
                    self._settle(cost_id, result, hit)  # a finished paid call is committed
            except (sqlite3.Error, ValueError):
                pass
        self.in_flight.clear()

    # --- results ----------------------------------------------------------------------------

    def _handle(self, req: JevRequest, result: JevResult, hit: bool, cost_id: int | None) -> None:
        if req.kind == "hook_candidate" and not self._valid_choice(req, result):
            choice = result.answers[HOOK_CANDIDATE_ID].get("choice")
            if hit and self._bypass_key(req) not in self.bypass:
                self._settle(cost_id, result, hit)
                self.bypass.add(self._bypass_key(req))
                self.queue.appendleft(req)  # ask again, past the cache
                return
            with transaction(self.conn):
                cost = self._settle(cost_id, result, hit)
                record_failure(
                    self.conn, self.run_id, STAGE,
                    f"hook_candidate answer {str(choice)[:20]!r} is not one of the candidate keys",
                    "skipped", record=_record(req),
                )
            self._count_call(hit, cost)
            self.report.failed += 1
            self.follow_ups.pop((req.unit_id, req.element), None)
            return
        self._store(req, result, hit, cost_id)
        if req.kind == "hook_candidate":
            self._queue_follow_up(req, result)

    def _valid_choice(self, req: JevRequest, result: JevResult) -> bool:
        follow_up = self.follow_ups.get((req.unit_id, req.element))
        if follow_up is None or follow_up.candidates is None:
            return True
        choice = result.answers[HOOK_CANDIDATE_ID].get("choice")
        return isinstance(choice, str) and choice in follow_up.candidates

    def _count_call(self, hit: bool, cost: float) -> None:
        if hit:
            self.report.cache_hits += 1
        else:
            self.report.calls += 1
            self.report.cost_usd += cost

    def _store(self, req: JevRequest, result: JevResult, hit: bool, cost_id: int | None) -> None:
        at = utc_now()
        with transaction(self.conn):
            cost = self._settle(cost_id, result, hit)
            share = cost / len(req.questions)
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
        self._count_call(hit, cost)

    def _queue_follow_up(self, req: JevRequest, result: JevResult) -> None:
        follow_up = self.follow_ups.pop((req.unit_id, req.element), None)
        if follow_up is None:
            return
        self.queue.appendleft(follow_up.with_hook_choice(result.answers[HOOK_CANDIDATE_ID].get("choice")))
