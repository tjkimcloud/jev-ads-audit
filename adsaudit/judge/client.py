"""Jev client: TypeSafe direct or OpenRouter, same request and response shape.

Adapted from jev-site-auditor's jev_client.py, with four changes for this project:
  - the model is pinned to a version, never an alias, so labels stay comparable across runs
  - questions are checked locally first, so an HTTP 422 means a bug and stops immediately
  - a response from any model outside the exact allowlist halts instead of mixing labels
  - 529 (overloaded) is retried alongside 429/5xx, with jittered exponential backoff
    (or the server's numeric Retry-After on 429/529, capped)
  - a 200 is only accepted if it parses and its answers match the questions asked

TypeSafe:   POST https://api.typesafe.ai/v1/systemone
OpenRouter: POST https://openrouter.ai/api/alpha/decisions (the chat endpoint rejects this model)
"""

from __future__ import annotations

import math
import os
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from typing import Any

import requests

from adsaudit.cache import DiskCache, cache_key

PROVIDERS = {
    "typesafe": {
        "endpoint": "https://api.typesafe.ai/v1/systemone",
        "model": "jev-1.13.0",
        "accepted_models": frozenset({"jev-1.13.0"}),
        "env_var": "TYPESAFE_API_KEY",
    },
    "openrouter": {
        "endpoint": "https://openrouter.ai/api/alpha/decisions",
        "model": "typesafe/jev-1.13",
        "accepted_models": frozenset({"typesafe/jev-1.13"}),
        "env_var": "OPENROUTER_API_KEY",
    },
}
RETRYABLE_STATUS = {429, 500, 502, 503, 504, 529}
RETRY_AFTER_STATUS = {429, 529}
MAX_RETRY_AFTER_S = 60.0
# Bump when JevResult or the stored shape changes, so old entries can never be read back.
CACHE_SCHEMA = 1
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
    if not isinstance(questions, dict):
        raise JevValidationError(f"questions must be a dict of id -> question, got {type(questions).__name__}")
    for qid, q in questions.items():
        if not isinstance(q, dict):
            raise JevValidationError(f"{qid}: question must be a dict, got {type(q).__name__}")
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


class _MalformedResponse(Exception):
    """A 200 whose body can't be used. Retried like a retryable status."""


def _parse_ok_body(resp: Any) -> tuple[dict, int]:
    """Returns (body, input_tokens) or raises _MalformedResponse."""
    try:
        data = resp.json()
    except ValueError as exc:  # json and requests JSON decode errors are both ValueErrors
        raise _MalformedResponse(f"body is not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise _MalformedResponse(f"body is a {type(data).__name__}, not an object")
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        raise _MalformedResponse(f"usage is a {type(usage).__name__}, not an object")
    tokens = usage.get("input_tokens", 0)
    if isinstance(tokens, bool) or not isinstance(tokens, int):
        raise _MalformedResponse(f"usage.input_tokens is {tokens!r}, not an integer")
    return data, tokens


def _check_model(provider: str, model: Any) -> None:
    accepted = PROVIDERS[provider]["accepted_models"]
    if model not in accepted:
        raise JevModelMismatch(
            f"Expected model in {sorted(accepted)} from {provider}, got {model!r}. "
            "Halting so labels from different model versions never mix."
        )


def answers_match(answers: Any, questions: dict) -> bool:
    """True if there is exactly one answer per question, each of the question's type."""
    if not isinstance(answers, dict) or set(answers) != set(questions):
        return False
    return all(isinstance(a, dict) and a.get("type") == questions[qid]["type"] for qid, a in answers.items())


def _retry_after_seconds(resp: Any) -> float | None:
    """The server's Retry-After in seconds (numeric form only), capped, or None if unusable."""
    value = (getattr(resp, "headers", None) or {}).get("Retry-After")
    if not isinstance(value, str):  # requests header values are always str
        return None
    try:
        seconds = float(value)
    except ValueError:
        return None  # HTTP-date form, or junk
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAX_RETRY_AFTER_S)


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
    """One Jev call with retries. max_retries is the total number of attempts (>= 1)."""
    if max_retries < 1:
        raise ValueError(f"max_retries must be at least 1, got {max_retries}")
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
        retry_after = None
        try:
            resp = requests.post(cfg["endpoint"], headers=headers, json=body, timeout=timeout)
        except requests.exceptions.RequestException as exc:
            # A retried timeout can bill twice if the server did process it; input pricing is tiny, accepted.
            last_error = f"Network error: {exc}"
        else:
            if resp.status_code == 200:
                try:
                    data, input_tokens = _parse_ok_body(resp)
                except _MalformedResponse as exc:
                    last_error = f"Malformed 200 response: {exc}"
                else:
                    model = data.get("model")
                    _check_model(name, model)
                    answers = data.get("answers")
                    if not answers_match(answers, questions):
                        raise JevAPIError(
                            f"Jev response doesn't match questions: asked {sorted(questions)}, got {answers!r}"
                        )
                    return JevResult(
                        answers=answers,
                        model=model,
                        input_tokens=input_tokens,
                        attempts=attempt,
                        latency_ms=int((time.monotonic() - started) * 1000),
                        provider=name,
                    )
            else:
                message = _error_message(resp)
                if resp.status_code == 422:
                    raise JevValidationError(
                        f"HTTP 422: {message}. The questions passed local checks, so the request builder has a bug."
                    )
                last_error = f"HTTP {resp.status_code}: {message}"
                if resp.status_code not in RETRYABLE_STATUS:
                    break
                if resp.status_code in RETRY_AFTER_STATUS:
                    retry_after = _retry_after_seconds(resp)
        if attempt < max_retries:
            sleep(retry_after if retry_after is not None else 2 ** (attempt - 1) + random.uniform(0, 0.5))

    raise JevAPIError(last_error)


def cached_call(
    cache: DiskCache, state: Any, questions: dict, *, provider: str | None = None, **kwargs: Any
) -> tuple[JevResult, bool]:
    """call_jev behind the disk cache. Returns (result, cache_hit).

    Cost is incurred only when cache_hit is False; callers should record cost only then.
    A hit comes back with attempts=0 and latency_ms=0, and input_tokens from the original call.
    An entry that no longer fits JevResult or the questions is treated as a miss and overwritten.
    """
    name = resolve_provider(provider)
    key = cache_key("jev", CACHE_SCHEMA, PROVIDERS[name]["model"], state, questions)
    stored = cache.get(key)
    if stored is not None:
        try:
            cached = JevResult(**stored)
        except (TypeError, KeyError):
            cached = None
        if cached is not None and answers_match(cached.answers, questions):
            return replace(cached, attempts=0, latency_ms=0), True
    result = call_jev(state, questions, provider=name, **kwargs)
    cache.put(key, asdict(result))
    return result, False
