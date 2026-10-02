"""Jev client: TypeSafe direct or OpenRouter, same request and response shape.

Adapted from jev-site-auditor's jev_client.py, with four changes for this project:
  - the model is pinned to a version, never an alias, so labels stay comparable across runs
  - questions are checked locally first, so an HTTP 422 means a bug and stops immediately
  - a response from a different model version halts instead of mixing labels
  - 529 (overloaded) is retried alongside 429/5xx, with jittered exponential backoff

TypeSafe:   POST https://api.typesafe.ai/v1/systemone
OpenRouter: POST https://openrouter.ai/api/alpha/decisions (the chat endpoint rejects this model)
"""

from __future__ import annotations

import os
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

import requests

from adsaudit.cache import DiskCache, cache_key

PROVIDERS = {
    "typesafe": {
        "endpoint": "https://api.typesafe.ai/v1/systemone",
        "model": "jev-1.13.0",
        "env_var": "TYPESAFE_API_KEY",
    },
    "openrouter": {
        "endpoint": "https://openrouter.ai/api/alpha/decisions",
        "model": "typesafe/jev-1.13",
        "env_var": "OPENROUTER_API_KEY",
    },
}
PINNED_VERSION = "1.13"
RETRYABLE_STATUS = {429, 500, 502, 503, 504, 529}
MAX_CHOICE_OPTIONS = 255
SCORE_LEVELS = (2, 10)


class JevAPIError(Exception):
    pass


class JevValidationError(JevAPIError):
    """The request was malformed: caught locally, or a 422 that local checks should have caught."""


class JevModelMismatch(JevAPIError):
    """The API answered with a model other than the pinned one."""


@dataclass(frozen=True)
class JevResult:
    answers: dict
    model: str | None
    input_tokens: int
    attempts: int
    latency_ms: int
    provider: str


def resolve_provider(provider: str | None) -> str:
    """An explicit provider wins; otherwise TypeSafe if its key is set, else OpenRouter."""
    if provider:
        if provider not in PROVIDERS:
            raise JevAPIError(f"Unknown Jev provider {provider!r}; expected one of {sorted(PROVIDERS)}")
        return provider
    if os.environ.get(PROVIDERS["typesafe"]["env_var"]):
        return "typesafe"
    return "openrouter"


def validate_questions(questions: dict) -> None:
    if not questions:
        raise JevValidationError("No questions given")
    for qid, q in questions.items():
        qtype = q.get("type")
        if qtype not in ("choice", "noul", "score"):
            raise JevValidationError(f"{qid}: type must be choice, noul or score, got {qtype!r}")
        if not q.get("instructions"):
            raise JevValidationError(f"{qid}: instructions are required")
        criteria = q.get("criteria")
        if qtype == "choice":
            if not isinstance(criteria, dict) or not 2 <= len(criteria) <= MAX_CHOICE_OPTIONS:
                raise JevValidationError(f"{qid}: choice needs a criteria map with 2-{MAX_CHOICE_OPTIONS} options")
        if qtype == "score":
            low, high = SCORE_LEVELS
            if not isinstance(criteria, (dict, list)) or not low <= len(criteria) <= high:
                raise JevValidationError(f"{qid}: score needs {low}-{high} criteria levels")


def _error_message(resp: Any) -> str:
    try:
        body = resp.json()
        # OpenRouter nests the message under "error", TypeSafe under "detail".
        return (body.get("error") or body.get("detail") or {}).get("message", resp.text)
    except Exception:
        return resp.text


def call_jev(
    state: Any,
    questions: dict,
    *,
    provider: str | None = None,
    api_key: str | None = None,
    max_retries: int = 4,
    timeout: float = 30,
    sleep: Callable[[float], None] = time.sleep,
) -> JevResult:
    validate_questions(questions)
    name = resolve_provider(provider)
    cfg = PROVIDERS[name]
    key = api_key or os.environ.get(cfg["env_var"])
    if not key:
        raise JevAPIError("No Jev API key found. Set TYPESAFE_API_KEY or OPENROUTER_API_KEY in .env")

    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    body = {"model": cfg["model"], "state": state, "questions": questions}
    started = time.monotonic()
    last_error = "no attempt made"

    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.post(cfg["endpoint"], headers=headers, json=body, timeout=timeout)
        except requests.exceptions.RequestException as exc:
            last_error = f"Network error: {exc}"
        else:
            if resp.status_code == 200:
                data = resp.json()
                model = data.get("model")
                if model is not None and PINNED_VERSION not in model:
                    raise JevModelMismatch(
                        f"Expected Jev {PINNED_VERSION}, got {model!r}. "
                        "Halting so labels from different model versions never mix."
                    )
                return JevResult(
                    answers=data.get("answers", {}),
                    model=model,
                    input_tokens=int(data.get("usage", {}).get("input_tokens", 0)),
                    attempts=attempt,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    provider=name,
                )
            message = _error_message(resp)
            if resp.status_code == 422:
                raise JevValidationError(
                    f"HTTP 422: {message}. The questions passed local checks, so the request builder has a bug."
                )
            last_error = f"HTTP {resp.status_code}: {message}"
            if resp.status_code not in RETRYABLE_STATUS:
                break
        if attempt < max_retries:
            sleep(2 ** (attempt - 1) + random.uniform(0, 0.5))

    raise JevAPIError(last_error)


def cached_call(
    cache: DiskCache, state: Any, questions: dict, *, provider: str | None = None, **kwargs: Any
) -> tuple[JevResult, bool]:
    """call_jev behind the disk cache. Returns (result, cache_hit)."""
    name = resolve_provider(provider)
    key = cache_key("jev", PROVIDERS[name]["model"], state, questions)
    stored = cache.get(key)
    if stored is not None:
        return JevResult(**stored), True
    result = call_jev(state, questions, provider=name, **kwargs)
    cache.put(key, asdict(result))
    return result, False
