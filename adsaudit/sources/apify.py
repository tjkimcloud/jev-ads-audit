"""A minimal Apify REST client (API v2) on `requests`: start an actor run, wait for it, read its dataset.

Endpoints used (docs.apify.com/api/v2; the older /v2/acts/ prefix still works, /v2/actors/ is canonical):
  POST /v2/actors/{user~actor}/runs        start a run; body = the actor input (JSON)
       query: waitForFinish (s, max 60), timeout (s), memory (MB), maxItems, maxTotalChargeUsd
  GET  /v2/actor-runs/{runId}              run status; query waitForFinish (s, max 60)
  POST /v2/actor-runs/{runId}/abort        stop a run that is taking too long
  GET  /v2/datasets/{datasetId}/items      query: offset, limit, clean=true, format=json

`maxItems` caps charges of pay-per-result actors only; `maxTotalChargeUsd` caps every pricing
model (the three library actors we use are pay-per-event), so callers pass both. The run's
`usageTotalUsd` can be preliminary right after it finishes: `run_actor` waits `settle_s`
(10 s, per Apify's docs) and reads the run once more before returning it.

Behaviour:
- The token comes from APIFY_TOKEN (or is passed in). It is held in a _Secret (repr "***"), sent
  only in the Authorization header (never in a URL), checked to be printable ASCII without
  whitespace before any request, and redacted from every error message before truncation.
  Logs name the method, path and status only.
- 429 and 500/502/503/504 are retried with Apify's documented backoff (a random wait between
  DELAY and 2 x DELAY, DELAY starting at 0.5 s and doubling), or a numeric Retry-After (capped
  at 60 s). Network errors are retried for reads; starting a run is retried
  only when the request surely did not arrive (connection errors), never after a read timeout,
  so a run is not started (and paid for) twice.
- 401/403 raise ApifyAuthError. Other 4xx raise ApifyError with the API's message.
- A run that ends in anything but SUCCEEDED raises ApifyRunFailed, which carries the run (and
  its `usageTotalUsd`, so the caller can still record what it cost). A run still going after
  `max_wait_s` is aborted and raises ApifyRunFailed.
Every error is a UserError, so the CLI prints it without a traceback.
"""

from __future__ import annotations

import logging
import math
import os
import random
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

import requests

from adsaudit.errors import UserError
from adsaudit.judge.client import _Secret

log = logging.getLogger(__name__)

API_BASE = "https://api.apify.com/v2"
TOKEN_ENV = "APIFY_TOKEN"
TERMINAL = frozenset({"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"})
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_S = 60.0
MAX_WAIT_PER_CALL_S = 60  # Apify's cap on waitForFinish
MAX_ERROR_CHARS = 500
_ACTOR = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}[/~][A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_ID = re.compile(r"^[A-Za-z0-9._~-]{1,100}$")


class ApifyError(UserError):
    """Apify refused or failed a request. Messages are redacted of the token."""


class ApifyAuthError(ApifyError):
    """No token, a malformed token, or HTTP 401/403."""


class ApifyTransientError(ApifyError):
    """Network trouble or 429/5xx after all retries; trying again later may work."""


@dataclass(frozen=True)
class ApifyRun:
    id: str
    status: str
    dataset_id: str | None
    usage_usd: float | None  # usageTotalUsd, when Apify reports it
    status_message: str | None = None

    @classmethod
    def from_api(cls, data: Any) -> "ApifyRun":
        if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not isinstance(data.get("status"), str):
            raise ApifyError("Apify returned a run without an id or status")
        usage = data.get("usageTotalUsd")
        ok = isinstance(usage, (int, float)) and not isinstance(usage, bool) and math.isfinite(usage) and usage >= 0
        dataset = data.get("defaultDatasetId")
        message = data.get("statusMessage")
        return cls(
            id=data["id"],
            status=data["status"],
            dataset_id=dataset if isinstance(dataset, str) else None,
            usage_usd=float(usage) if ok else None,
            status_message=message if isinstance(message, str) else None,
        )


class ApifyRunFailed(ApifyError):
    def __init__(self, run: ApifyRun, message: str):
        self.run = run
        super().__init__(message)


def actor_path(actor_id: str) -> str:
    """"user/actor" or "user~actor" -> "user~actor" (the form the API takes in a URL path)."""
    if not isinstance(actor_id, str) or not _ACTOR.match(actor_id) or ".." in actor_id:
        raise ValueError(f"not an Apify actor id: {actor_id!r}; expected user/actor-name")
    return actor_id.replace("/", "~")


def _check_id(value: str, what: str) -> str:
    if not isinstance(value, str) or not _ID.match(value) or ".." in value:
        raise ApifyError(f"Apify returned an unusable {what}")
    return value


def _truncate(text: str) -> str:
    return text if len(text) <= MAX_ERROR_CHARS else f"{text[:MAX_ERROR_CHARS]}... [{len(text) - MAX_ERROR_CHARS} more chars]"


def _retry_after(resp: Any) -> float | None:
    value = (getattr(resp, "headers", None) or {}).get("Retry-After")
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_S)


def _api_message(resp: Any) -> str:
    try:
        body = resp.json()
        error = body.get("error") if isinstance(body, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        if message:
            return str(message)
    except Exception:
        pass
    return str(getattr(resp, "text", "") or "")


class ApifyClient:
    def __init__(
        self,
        token: str | _Secret | None,
        *,
        base_url: str = API_BASE,
        timeout: float = 30.0,
        max_retries: int = 4,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        session: Any = None,
    ) -> None:
        if not isinstance(max_retries, int) or max_retries < 1:
            raise ValueError("max_retries must be an int >= 1")
        self._secret = token if isinstance(token, _Secret) else _Secret(token or "")
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._session = session if session is not None else requests.Session()

    def __repr__(self) -> str:
        return f"ApifyClient(base_url={self._base!r}, token=***)"

    @classmethod
    def from_env(cls, **kwargs: Any) -> "ApifyClient":
        token = os.environ.get(TOKEN_ENV)
        if not token:
            raise ApifyAuthError(f"{TOKEN_ENV} is not set: add your Apify API token to .env (see docs/providers/apify.md)")
        return cls(_Secret(token), **kwargs)

    # --- HTTP -----------------------------------------------------------------------------------

    def _clean(self, text: Any) -> str:
        return _truncate(self._secret.redact(str(text)))

    def _send(self, method: str, path: str, params: dict | None, body: Any, read_timeout: float) -> Any:
        """The only place the token is revealed."""
        headers = {"Authorization": f"Bearer {self._secret.reveal()}", "Accept": "application/json"}
        return self._session.request(
            method, f"{self._base}{path}", params=params, headers=headers, json=body, timeout=read_timeout
        )

    def _request(self, method: str, path: str, *, params: dict | None = None, body: Any = None,
                 extra_wait_s: float = 0, start: bool = False) -> Any:
        if not self._secret:
            raise ApifyAuthError(f"no Apify token: set {TOKEN_ENV} in .env")
        if not self._secret.is_header_safe():
            raise ApifyAuthError(f"{TOKEN_ENV} has invalid characters (whitespace or non-ASCII); copy it again")
        last = "no attempt made"
        for attempt in range(1, self._max_retries + 1):
            wait: float | None = None
            try:
                resp = self._send(method, path, params, body, self._timeout + extra_wait_s)
            except requests.ReadTimeout as exc:
                last = f"timed out: {type(exc).__name__}"
                if start:
                    raise ApifyTransientError(
                        f"starting the Apify run timed out; check the Apify console before retrying ({path})"
                    ) from None
            except requests.RequestException as exc:
                last = f"network error: {self._clean(exc)}"
            else:
                status = resp.status_code
                log.debug("apify %s %s -> %s", method, path, status)
                if 200 <= status < 300:
                    try:
                        return resp.json()
                    except ValueError:
                        raise ApifyError(f"Apify returned malformed JSON for {method} {path}") from None
                message = self._clean(_api_message(resp))
                if status in (401, 403):
                    raise ApifyAuthError(f"Apify rejected the token (HTTP {status}): {message}")
                if status not in RETRY_STATUSES:
                    raise ApifyError(f"Apify {method} {path} failed with HTTP {status}: {message}")
                last = f"HTTP {status}: {message}"
                wait = _retry_after(resp)
            if attempt < self._max_retries:
                delay = 0.5 * 2 ** (attempt - 1)
                pause = wait if wait is not None else min(random.uniform(delay, 2 * delay), MAX_RETRY_AFTER_S)
                log.info("apify %s %s: attempt %d failed, retrying in %.1fs", method, path, attempt, pause)
                self._sleep(pause)
        raise ApifyTransientError(f"Apify {method} {path} failed after {self._max_retries} attempts: {last}")

    # --- runs -----------------------------------------------------------------------------------

    def start_run(
        self,
        actor_id: str,
        run_input: dict,
        *,
        max_items: int | None = None,
        max_total_charge_usd: float | None = None,
        timeout_s: int | None = None,
        memory_mb: int | None = None,
        wait_s: int = MAX_WAIT_PER_CALL_S,
    ) -> ApifyRun:
        params: dict[str, Any] = {}
        if max_items is not None:
            params["maxItems"] = int(max_items)
        if max_total_charge_usd is not None:
            params["maxTotalChargeUsd"] = round(float(max_total_charge_usd), 4)
        if timeout_s is not None:
            params["timeout"] = int(timeout_s)
        if memory_mb is not None:
            params["memory"] = int(memory_mb)
        params["waitForFinish"] = min(int(wait_s), MAX_WAIT_PER_CALL_S)
        body = self._request("POST", f"/actors/{actor_path(actor_id)}/runs", params=params, body=run_input,
                             extra_wait_s=params["waitForFinish"], start=True)
        return ApifyRun.from_api(body.get("data") if isinstance(body, dict) else None)

    def get_run(self, run_id: str, *, wait_s: int = MAX_WAIT_PER_CALL_S) -> ApifyRun:
        wait = min(int(wait_s), MAX_WAIT_PER_CALL_S)
        body = self._request("GET", f"/actor-runs/{_check_id(run_id, 'run id')}", params={"waitForFinish": wait},
                             extra_wait_s=wait)
        return ApifyRun.from_api(body.get("data") if isinstance(body, dict) else None)

    def abort_run(self, run_id: str) -> None:
        self._request("POST", f"/actor-runs/{_check_id(run_id, 'run id')}/abort")

    def wait_for_run(self, run: ApifyRun, *, max_wait_s: float = 1800) -> ApifyRun:
        """Poll until the run is finished. Aborts it and raises ApifyRunFailed after max_wait_s."""
        deadline = self._clock() + max_wait_s
        while run.status not in TERMINAL:
            if self._clock() >= deadline:
                try:
                    self.abort_run(run.id)
                except ApifyError as exc:
                    log.warning("could not abort Apify run %s: %s", run.id, exc)
                raise ApifyRunFailed(run, f"Apify run {run.id} did not finish within {max_wait_s:g}s; aborted it")
            run = self.get_run(run.id)
        return run

    def run_actor(self, actor_id: str, run_input: dict, *, max_wait_s: float = 1800, settle_s: float = 10,
                  **options: Any) -> ApifyRun:
        """Start a run and wait for it. Returns the SUCCEEDED run, else raises ApifyRunFailed.

        After the run finishes, waits `settle_s` and reads it again so `usage_usd` is final.
        """
        run = self.wait_for_run(self.start_run(actor_id, run_input, **options), max_wait_s=max_wait_s)
        if settle_s > 0:
            self._sleep(settle_s)
            try:
                settled = self.get_run(run.id, wait_s=0)
                if settled.status == run.status:
                    run = settled
            except ApifyError as exc:
                log.info("could not re-read Apify run %s for final costs: %s", run.id, exc)
        if run.status != "SUCCEEDED":
            detail = f": {self._clean(run.status_message)}" if run.status_message else ""
            raise ApifyRunFailed(run, f"Apify run {run.id} of {actor_id} ended {run.status}{detail}")
        return run

    # --- datasets -------------------------------------------------------------------------------

    def dataset_items(self, dataset_id: str, *, limit: int | None = None, page_size: int = 500) -> Iterator[dict]:
        """The dataset's items, page by page (only JSON objects; anything else is skipped)."""
        path = f"/datasets/{_check_id(dataset_id, 'dataset id')}/items"
        offset = 0
        returned = 0
        while limit is None or returned < limit:
            want = page_size if limit is None else min(page_size, limit - returned)
            page = self._request("GET", path, params={"offset": offset, "limit": want, "clean": "true", "format": "json"})
            if not isinstance(page, list):
                raise ApifyError(f"Apify returned something other than a list for dataset {dataset_id}")
            for item in page:
                if isinstance(item, dict) and (limit is None or returned < limit):
                    returned += 1
                    yield item
            if len(page) < want:
                return
            offset += len(page)
