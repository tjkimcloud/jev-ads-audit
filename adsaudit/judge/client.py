"""Jev client: TypeSafe direct or OpenRouter, same request and response shape.

Adapted from jev-site-auditor's jev_client.py. What changed for this project:
  - The model is pinned to a version, never an alias, and a response is accepted only if its
    `model` is in that provider's exact allowlist. Anything else (another version, a missing or
    non-string model) halts, so labels from different model versions never mix.
  - Questions are validated locally and the request body is serialized once, strictly
    (no NaN/infinity, nothing that isn't plain JSON), before any network call. So an HTTP 422
    means the request builder has a bug, and stops the run.
  - A 200 is accepted only if it parses, its token usage is an integer, and its answers match
    the questions asked (same ids, same types).
  - Exactly these statuses are retried: 429, 500, 502, 503, 504 and 529 (overloaded), with
    jittered exponential backoff, or the server's numeric Retry-After on 429/529 (capped at 60s).
    Network errors and malformed 200s are retried the same way. Every other status, including
    401/403, 408 and 501, is not retried.
  - The API key must be printable ASCII with no whitespace, checked before any request; key
    errors never echo the key.
  - cached_call puts the call behind a content-addressed disk cache (see adsaudit.cache).
  - Error messages quoting a response body are truncated to 500 characters.

Exceptions, i.e. what a batch runner catches. Everything derives from JevAPIError.
  JevFatalError: stop the run; retrying or moving to the next item won't help.
    JevValidationError   bad questions or state (caught locally), or an HTTP 422
    JevAuthError         no API key, a key with invalid characters, or HTTP 401/403
    JevModelMismatch     the API answered with a model outside the allowlist
    JevResponseMismatch  the answers don't match the questions asked
    (other non-retryable HTTP statuses, e.g. 400/404, raise JevFatalError itself)
  JevTransientError: this item failed after all retries (network error, 429/5xx/529, or a
    malformed 200). Safe to record the failure and continue with the next item.
Bad arguments (max_retries not an int >= 1, provider not a str or None) raise ValueError,
a programming error. An unknown provider name is a JevFatalError.

TypeSafe:   POST https://api.typesafe.ai/v1/systemone
OpenRouter: POST https://openrouter.ai/api/alpha/decisions (the chat endpoint rejects this model)
"""

from __future__ import annotations

import json
import math
import os
import random
import time
import warnings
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
AUTH_STATUS = {401, 403}
MAX_RETRY_AFTER_S = 60.0
MAX_ERROR_CHARS = 500
# Bump when JevResult or the stored shape changes, so old entries can never be read back.
CACHE_SCHEMA = 1
MAX_CHOICE_OPTIONS = 255
SCORE_LEVELS = (2, 10)


class JevAPIError(Exception):
    """Base of every error this client raises."""


class JevFatalError(JevAPIError):
    """Stop the run: retrying, or moving on to the next item, won't help."""


class JevTransientError(JevAPIError):
    """This item failed after all retries; safe to record and continue."""


class JevValidationError(JevFatalError):
    """The request was malformed: caught locally, or a 422 that local checks should have caught."""


class JevAuthError(JevFatalError):
    """No API key, or the API rejected it (401/403)."""


class JevModelMismatch(JevFatalError):
    """The API answered with a model outside the provider's allowlist."""


class JevResponseMismatch(JevFatalError):
    """The API's answers don't match the questions asked."""


@dataclass(frozen=True)
class JevResult:
    """One Jev answer set.

    attempts:   requests made, including the successful one (0 on a cache hit).
    latency_ms: total wall time of call_jev, including retries and backoff sleeps (0 on a cache hit).
    """

    answers: dict
    model: str | None
    input_tokens: int
    attempts: int
    latency_ms: int
    provider: str


def _truncate(text: Any, limit: int = MAX_ERROR_CHARS) -> str:
    text = str(text)
    return text if len(text) <= limit else f"{text[:limit]}... [{len(text) - limit} more chars]"


def resolve_provider(provider: str | None) -> str:
    """An explicit provider wins; otherwise TypeSafe if its key is set, else OpenRouter."""
    if provider is not None:
        if not isinstance(provider, str):
            raise ValueError(f"provider must be a str or None, got {type(provider).__name__}")
        if provider not in PROVIDERS:
            raise JevFatalError(f"Unknown Jev provider {provider!r}; expected one of {sorted(PROVIDERS)}")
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
        if not isinstance(qid, str) or not qid:
            raise JevValidationError(f"question ids must be non-empty strings, got {_truncate(repr(qid))}")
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


def _is_token_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_ok_body(resp: Any) -> tuple[dict, int]:
    """Returns (body, input_tokens) or raises _MalformedResponse."""
    try:
        data = resp.json()
    except ValueError as exc:  # json and requests JSON decode errors are both ValueErrors
        raise _MalformedResponse(f"body is not JSON ({_truncate(exc)})") from exc
    if not isinstance(data, dict):
        raise _MalformedResponse(f"body is a {type(data).__name__}, not an object")
    usage = data.get("usage") or {}
    if not isinstance(usage, dict):
        raise _MalformedResponse(f"usage is a {type(usage).__name__}, not an object")
    tokens = usage.get("input_tokens", 0)
    if not _is_token_count(tokens):
        raise _MalformedResponse(f"usage.input_tokens is {_truncate(repr(tokens))}, not a non-negative integer")
    return data, tokens


def _model_accepted(provider: str, model: Any) -> bool:
    return isinstance(model, str) and model in PROVIDERS[provider]["accepted_models"]


def _check_model(provider: str, model: Any) -> None:
    if not _model_accepted(provider, model):
        raise JevModelMismatch(
            f"Expected model in {sorted(PROVIDERS[provider]['accepted_models'])} from {provider}, "
            f"got {_truncate(repr(model))}. Halting so labels from different model versions never mix."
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
    """The API's error message, truncated. OpenRouter nests it under "error", TypeSafe under "detail"."""
    message = None
    try:
        body = resp.json()
        detail = (body.get("error") or body.get("detail")) if isinstance(body, dict) else None
        message = detail.get("message") if isinstance(detail, dict) else detail
    except Exception:
        pass
    return _truncate(message if message else resp.text)


def _serialize_body(model: str, state: Any, questions: dict) -> bytes:
    try:
        text = json.dumps({"model": model, "state": state, "questions": questions}, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise JevValidationError(
            f"Request is not plain JSON (no NaN/infinity, nesting not too deep): {_truncate(exc)}"
        ) from exc
    return text.encode("utf-8")


def _key_is_clean(key: str) -> bool:
    """Printable ASCII with no whitespace (0x21-0x7E), so it can't break or leak via a header."""
    return isinstance(key, str) and key.isascii() and all(0x21 <= ord(c) <= 0x7E for c in key)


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
    """One Jev call with retries. Raises per the exception contract in the module docstring.

    max_retries is the total number of attempts (>= 1), not the number of retries after the first.
    """
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 1:
        raise ValueError(f"max_retries must be an int of at least 1, got {max_retries!r}")
    validate_questions(questions)
    name = resolve_provider(provider)
    cfg = PROVIDERS[name]
    key = api_key or os.environ.get(cfg["env_var"])
    if not key:
        raise JevAuthError("No Jev API key found. Set TYPESAFE_API_KEY or OPENROUTER_API_KEY in .env")
    if not _key_is_clean(key):
        # Never echo the key, not even a fragment: it may be a real key with a stray newline.
        raise JevAuthError(f"API key contains invalid characters (check {cfg['env_var']} for whitespace or quotes)")

    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    data = _serialize_body(cfg["model"], state, questions)
    started = time.monotonic()
    last_error = "no attempt made"

    for attempt in range(1, max_retries + 1):
        retry_after = None
        header_rejected = False
        try:
            resp = requests.post(cfg["endpoint"], headers=headers, data=data, timeout=timeout)
        except (requests.exceptions.InvalidHeader, UnicodeError):
            # These messages can quote the Authorization header. Bind nothing and raise only after
            # the except block has exited, so the new error's __context__ can't reach the original.
            header_rejected = True
        except requests.exceptions.RequestException as exc:
            # A retried timeout can bill twice if the server did process it; input pricing is tiny, accepted.
            last_error = f"Network error: {_truncate(exc)}"
        else:
            status = resp.status_code
            if status == 200:
                try:
                    body, input_tokens = _parse_ok_body(resp)
                except _MalformedResponse as exc:
                    last_error = f"Malformed 200 response: {exc}"
                else:
                    model = body.get("model")
                    _check_model(name, model)
                    answers = body.get("answers")
                    if not answers_match(answers, questions):
                        raise JevResponseMismatch(
                            f"Jev response doesn't match questions: asked {_truncate(sorted(map(str, questions)))}, "
                            f"got {_truncate(repr(answers))}"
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
                if status == 422:
                    raise JevValidationError(
                        f"HTTP 422: {message}. The questions passed local checks, so the request builder has a bug."
                    )
                if status in AUTH_STATUS:
                    raise JevAuthError(f"HTTP {status}: {message}")
                if status not in RETRYABLE_STATUS:
                    raise JevFatalError(f"HTTP {status}: {message}")
                last_error = f"HTTP {status}: {message}"
                if status in RETRY_AFTER_STATUS:
                    retry_after = _retry_after_seconds(resp)
        if header_rejected:
            raise JevAuthError("API key could not be sent in a request header")
        if attempt < max_retries:
            sleep(retry_after if retry_after is not None else 2 ** (attempt - 1) + random.uniform(0, 0.5))

    raise JevTransientError(f"Gave up after {max_retries} attempts. {last_error}")


def _usable_cache_entry(stored: Any, provider: str, questions: dict) -> JevResult | None:
    """The stored entry as a JevResult, or None if it no longer fits what call_jev would accept."""
    try:
        cached = JevResult(**stored)
    except (TypeError, KeyError):
        return None
    if not (
        cached.provider == provider
        and _model_accepted(provider, cached.model)
        and _is_token_count(cached.input_tokens)
        and answers_match(cached.answers, questions)
    ):
        return None
    return cached


def cached_call(
    cache: DiskCache, state: Any, questions: dict, *, provider: str | None = None, **kwargs: Any
) -> tuple[JevResult, bool]:
    """call_jev behind the disk cache. Returns (result, cache_hit).

    Cost is incurred only when cache_hit is False; callers should record cost only then.
    A hit comes back with attempts=0 and latency_ms=0, and input_tokens from the original call.
    An entry that no longer passes the model, token and answer checks is a miss and is overwritten.
    If the cache write fails, a RuntimeWarning is issued and the paid result is still returned.
    """
    validate_questions(questions)
    name = resolve_provider(provider)
    try:
        key = cache_key("jev", CACHE_SCHEMA, PROVIDERS[name]["model"], state, questions)
    except ValueError as exc:
        raise JevValidationError(str(exc)) from exc
    stored = cache.get(key)
    if stored is not None:
        cached = _usable_cache_entry(stored, name, questions)
        if cached is not None:
            return replace(cached, attempts=0, latency_ms=0), True
    result = call_jev(state, questions, provider=name, **kwargs)
    try:
        cache.put(key, asdict(result))
    except OSError as exc:
        warnings.warn(f"Jev cache write failed, result not cached: {exc}", RuntimeWarning, stacklevel=2)
    return result, False
