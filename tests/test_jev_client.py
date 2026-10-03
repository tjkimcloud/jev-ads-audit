import json
import threading
import traceback
import urllib.parse
from unittest.mock import MagicMock, patch

import pytest
import requests

from adsaudit.cache import DiskCache
from adsaudit.judge import client

NOUL_Q = {"q": {"type": "noul", "instructions": "Does the text mention the sky?"}}
POST = "adsaudit.judge.client.requests.post"
SECRET = "test-fake-key-not-real-0123"  # fake; shaped so the leak checks can spot fragments


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Every HTTP call made through requests fails loudly unless the test patches requests.post."""

    def refuse(*args, **kwargs):
        raise RuntimeError("test tried to reach the network; patch requests.post")

    monkeypatch.setattr(requests.sessions.Session, "request", refuse)


@pytest.fixture(autouse=True)
def _clear_keys(monkeypatch):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


def _resp(status, body, headers=None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    r.text = str(body)
    r.headers = headers or {}
    return r


def _sent(post):
    """The JSON body of the last request, as the server would decode it."""
    return json.loads(post.call_args.kwargs["data"])


def _raising_json(exc):
    r = _resp(200, None)
    r.json.side_effect = exc
    return r


def _not_json():
    r = _resp(200, None)
    r.json.side_effect = ValueError("Expecting value")
    r.text = "<html>"
    return r


def _ok(model="jev-1.13.0"):
    return {"model": model, "answers": {"q": {"type": "noul", "noul": 0.9}}, "usage": {"input_tokens": 120, "output_tokens": 0}}


def test_sends_pinned_model_and_parses_result():
    with patch(POST, return_value=_resp(200, _ok())) as post:
        result = client.call_jev("the sky is blue", NOUL_Q, provider="typesafe", api_key="k")
    assert _sent(post)["model"] == "jev-1.13.0"
    assert _sent(post)["state"] == "the sky is blue"
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer k"
    assert post.call_args.kwargs["headers"]["Content-Type"] == "application/json"
    assert "json" not in post.call_args.kwargs
    assert result.answers == _ok()["answers"]
    assert result.input_tokens == 120
    assert result.attempts == 1
    assert result.provider == "typesafe"


def test_openrouter_uses_its_pinned_name():
    with patch(POST, return_value=_resp(200, _ok("typesafe/jev-1.13"))) as post:
        client.call_jev("x", NOUL_Q, provider="openrouter", api_key="k")
    assert _sent(post)["model"] == "typesafe/jev-1.13"


def test_retries_on_529_then_succeeds():
    sleeps = []
    responses = [_resp(529, {"detail": {"message": "overloaded"}}), _resp(200, _ok())]
    with patch(POST, side_effect=responses):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    assert result.attempts == 2
    assert len(sleeps) == 1


def test_gives_up_after_max_retries():
    with patch(POST, return_value=_resp(429, {"detail": {"message": "slow down"}})):
        with pytest.raises(client.JevTransientError, match="slow down"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", max_retries=3, sleep=lambda s: None)


def test_422_fails_immediately_as_a_bug():
    with patch(POST, return_value=_resp(422, {"detail": {"message": "bad body"}})) as post:
        with pytest.raises(client.JevValidationError):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 1


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_is_fatal_and_not_retried(status):
    sleeps = []
    with patch(POST, return_value=_resp(status, {"detail": {"message": "bad key"}})) as post:
        with pytest.raises(client.JevAuthError, match="bad key"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET, sleep=sleeps.append)
    assert post.call_count == 1
    assert sleeps == []


def test_different_model_version_halts():
    with patch(POST, return_value=_resp(200, _ok("jev-1.14.0"))):
        with pytest.raises(client.JevModelMismatch):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")


@pytest.mark.parametrize(
    "questions",
    [
        {},
        {"q": {"type": "guess", "instructions": "?"}},
        {"q": {"type": "noul"}},
        {"q": {"type": "choice", "instructions": "?", "criteria": {"only": "one option"}}},
        {"q": {"type": "score", "instructions": "?", "criteria": [f"level {i}" for i in range(11)]}},
        {"q": "not a dict"},
        ["q"],
    ],
)
def test_invalid_questions_never_reach_the_api(questions):
    with patch(POST) as post:
        with pytest.raises(client.JevValidationError):
            client.call_jev("x", questions, provider="typesafe", api_key="k")
    post.assert_not_called()


def test_missing_key_is_reported():
    with pytest.raises(client.JevAuthError, match="No Jev API key"):
        client.call_jev("x", NOUL_Q, provider="typesafe")


def test_typesafe_preferred_when_its_key_is_set(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", "a")
    monkeypatch.setenv("OPENROUTER_API_KEY", "b")
    assert client.resolve_provider(None) == "typesafe"


def test_cached_call_hits_network_once(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _ok())) as post:
        first, hit1 = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
        second, hit2 = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert post.call_count == 1
    assert (hit1, hit2) == (False, True)
    assert second.answers == first.answers


# --- Regression tests: strict model allowlist ---------------------------------


@pytest.mark.parametrize("model", ["jev-1.130.0", "jev-11.13.0", "jev-2.1.13", "jev-1.13.0-rc9", "jev-1.13", None])
def test_only_the_exact_pinned_model_is_accepted(model):
    with patch(POST, return_value=_resp(200, _ok(model))):
        with pytest.raises(client.JevModelMismatch, match="jev-1.13.0"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")


def test_missing_model_field_halts():
    body = _ok()
    del body["model"]
    with patch(POST, return_value=_resp(200, body)):
        with pytest.raises(client.JevModelMismatch, match="None"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")


def test_allowlist_is_per_provider():
    with patch(POST, return_value=_resp(200, _ok("jev-1.13.0"))):
        with pytest.raises(client.JevModelMismatch, match="typesafe/jev-1.13"):
            client.call_jev("x", NOUL_Q, provider="openrouter", api_key="k")


# --- Regression tests: malformed 200 responses --------------------------------


def _with(**changes):
    body = _ok()
    body.update(changes)
    return body


MALFORMED_200 = [
    pytest.param(_not_json, id="non-json"),
    pytest.param(lambda: _resp(200, ["not", "a", "dict"]), id="non-dict-body"),
    pytest.param(lambda: _resp(200, _with(usage="lots")), id="non-dict-usage"),
    pytest.param(lambda: _resp(200, _with(usage={"input_tokens": "120"})), id="str-tokens"),
    pytest.param(lambda: _resp(200, _with(usage={"input_tokens": 1.5})), id="float-tokens"),
    pytest.param(lambda: _resp(200, _with(usage={"input_tokens": True})), id="bool-tokens"),
    pytest.param(lambda: _resp(200, _with(usage={"input_tokens": -1})), id="negative-tokens"),
    pytest.param(lambda: _raising_json(RecursionError("maximum recursion depth exceeded")), id="too-deep"),
]


@pytest.mark.parametrize("bad", MALFORMED_200)
def test_malformed_200_is_retried(bad):
    with patch(POST, side_effect=[bad(), _resp(200, _ok())]):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert result.attempts == 2


@pytest.mark.parametrize("bad", MALFORMED_200)
def test_malformed_200_gives_up_as_api_error(bad):
    with patch(POST, side_effect=lambda *a, **k: bad()) as post:
        with pytest.raises(client.JevTransientError, match="Malformed"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", max_retries=3, sleep=lambda s: None)
    assert post.call_count == 3


def test_null_usage_counts_as_zero_tokens():
    with patch(POST, return_value=_resp(200, _with(usage=None))):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")
    assert result.input_tokens == 0


# --- Regression tests: answers must match the questions -----------------------

MISMATCHED_ANSWERS = [
    pytest.param({}, id="missing-qid"),
    pytest.param({"q": {"type": "noul", "noul": 0.9}, "extra": {"type": "noul", "noul": 0.1}}, id="extra-qid"),
    pytest.param({"q": {"type": "choice", "choice": "a"}}, id="wrong-type"),
    pytest.param({"q": 0.9}, id="non-dict-answer"),
    pytest.param(["q"], id="non-dict-answers"),
    pytest.param(None, id="null-answers"),
]


@pytest.mark.parametrize("answers", MISMATCHED_ANSWERS)
def test_answers_that_dont_match_questions_fail_without_retry(answers):
    with patch(POST, return_value=_resp(200, _with(answers=answers))) as post:
        with pytest.raises(client.JevResponseMismatch, match="doesn't match questions"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 1


def test_mismatched_answers_are_never_cached(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _with(answers={}))):
        with pytest.raises(client.JevAPIError):
            client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert not list(tmp_path.rglob("*.json"))


# --- Regression tests: cache robustness ---------------------------------------


def _overwrite_all_entries(tmp_path, content):
    entries = list((tmp_path / "jev").rglob("*.json"))
    assert entries
    for path in entries:
        path.write_text(content)


@pytest.mark.parametrize(
    "stale",
    [
        pytest.param('{"answers": {}}', id="missing-fields"),
        pytest.param("[1, 2]", id="not-a-dict"),
        pytest.param(
            '{"answers": {"q": {"type": "choice"}}, "model": "jev-1.13.0", "input_tokens": 1,'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe"}',
            id="answers-mismatch",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": "jev-1.13.0", "input_tokens": 1,'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe", "new_field": 1}',
            id="unknown-field",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": "jev-1.14.0", "input_tokens": 1,'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe"}',
            id="model-not-allowed",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": ["jev-1.13.0"], "input_tokens": 1,'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe"}',
            id="model-not-a-string",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": "jev-1.13.0", "input_tokens": "1",'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe"}',
            id="str-tokens",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": "jev-1.13.0", "input_tokens": true,'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe"}',
            id="bool-tokens",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": "jev-1.13.0", "input_tokens": -1,'
            ' "attempts": 1, "latency_ms": 1, "provider": "typesafe"}',
            id="negative-tokens",
        ),
        pytest.param(
            '{"answers": {"q": {"type": "noul", "noul": 0.9}}, "model": "jev-1.13.0", "input_tokens": 1,'
            ' "attempts": 1, "latency_ms": 1, "provider": "openrouter"}',
            id="other-provider",
        ),
    ],
)
def test_stale_cache_entry_is_a_miss_and_is_overwritten(tmp_path, stale):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _ok())) as post:
        client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
        _overwrite_all_entries(tmp_path, stale)
        refreshed, hit = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
        _, hit_after = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert hit is False
    assert refreshed.answers == _ok()["answers"]
    assert hit_after is True
    assert post.call_count == 2


def test_cache_schema_is_part_of_the_key(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _ok())) as post:
        client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
        monkeypatch.setattr(client, "CACHE_SCHEMA", client.CACHE_SCHEMA + 1)
        _, hit = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert hit is False
    assert post.call_count == 2


def test_cache_hit_reports_no_attempts_or_latency(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _ok())):
        first, _ = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
        second, hit = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert first.attempts == 1
    assert hit is True
    assert (second.attempts, second.latency_ms) == (0, 0)
    assert second.input_tokens == first.input_tokens


def test_non_json_state_fails_loudly_before_any_call(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST) as post:
        with pytest.raises(client.JevValidationError, match="plain JSON"):
            client.cached_call(cache, object(), NOUL_Q, provider="typesafe", api_key="k")
    post.assert_not_called()


# --- Regression tests: retry arguments and Retry-After -------------------------


@pytest.mark.parametrize("max_retries", [0, -1, True, 1.5, "3", None])
def test_max_retries_below_one_is_rejected(max_retries):
    with patch(POST) as post:
        with pytest.raises(ValueError):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", max_retries=max_retries)
    post.assert_not_called()


def _sleeps_after(first_response):
    sleeps = []
    with patch(POST, side_effect=[first_response, _resp(200, _ok())]):
        client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    return sleeps


@pytest.mark.parametrize("status", [429, 529])
def test_retry_after_seconds_is_honored(status):
    assert _sleeps_after(_resp(status, {}, {"Retry-After": "7"})) == [7.0]


def test_retry_after_is_capped_at_60s():
    assert _sleeps_after(_resp(429, {}, {"Retry-After": "600"})) == [60.0]


@pytest.mark.parametrize("value", ["Wed, 21 Oct 2026 07:28:00 GMT", "-5", "nan", "inf", ""])
def test_unusable_retry_after_falls_back_to_backoff(value):
    [slept] = _sleeps_after(_resp(429, {}, {"Retry-After": value}))
    assert 1 <= slept <= 1.5


def test_retry_after_ignored_for_other_retryable_statuses():
    [slept] = _sleeps_after(_resp(503, {}, {"Retry-After": "7"}))
    assert 1 <= slept <= 1.5


# --- Regression tests: exception contract (fatal vs transient) ---------------


def test_error_hierarchy():
    for fatal in (client.JevModelMismatch, client.JevValidationError, client.JevAuthError, client.JevResponseMismatch):
        assert issubclass(fatal, client.JevFatalError)
    assert issubclass(client.JevFatalError, client.JevAPIError)
    assert issubclass(client.JevTransientError, client.JevAPIError)
    assert not issubclass(client.JevTransientError, client.JevFatalError)


@pytest.mark.parametrize("status", [400, 404])
def test_other_non_retryable_statuses_are_fatal(status):
    sleeps = []
    with patch(POST, return_value=_resp(status, {"error": {"message": "nope"}})) as post:
        with pytest.raises(client.JevFatalError, match="nope") as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    assert not isinstance(info.value, client.JevTransientError)
    assert post.call_count == 1
    assert sleeps == []


def test_422_is_a_fatal_validation_error():
    with patch(POST, return_value=_resp(422, {"detail": {"message": "bad body"}})):
        with pytest.raises(client.JevValidationError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert isinstance(info.value, client.JevFatalError)


def test_unknown_provider_is_fatal():
    with pytest.raises(client.JevFatalError):
        client.resolve_provider("acme")


@pytest.mark.parametrize("exc", [requests.exceptions.Timeout("read timed out"), requests.exceptions.ConnectionError("refused")])
def test_network_error_is_retried(exc):
    sleeps = []
    with patch(POST, side_effect=[exc, _resp(200, _ok())]):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    assert result.attempts == 2
    assert len(sleeps) == 1


@pytest.mark.parametrize("exc", [requests.exceptions.Timeout("read timed out"), requests.exceptions.ConnectionError("refused")])
def test_network_error_exhausted_is_transient(exc):
    sleeps = []
    with patch(POST, side_effect=exc) as post:
        with pytest.raises(client.JevTransientError, match="Network error"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", max_retries=3, sleep=sleeps.append)
    assert post.call_count == 3
    assert len(sleeps) == 2


def test_5xx_exhausted_is_transient():
    with patch(POST, return_value=_resp(529, {"detail": {"message": "overloaded"}})):
        with pytest.raises(client.JevTransientError):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", max_retries=2, sleep=lambda s: None)


def test_model_that_is_not_a_string_halts():
    with patch(POST, return_value=_resp(200, _ok(["jev-1.13.0"]))):
        with pytest.raises(client.JevModelMismatch):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")


# --- Regression tests: request serialization ---------------------------------


@pytest.mark.parametrize("state", [float("nan"), {"score": float("inf")}, object(), {"when": {1, 2}}])
def test_unserializable_state_never_reaches_the_api(state):
    sleeps = []
    with patch(POST) as post:
        with pytest.raises(client.JevValidationError):
            client.call_jev(state, NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    post.assert_not_called()
    assert sleeps == []


def test_body_is_serialized_once_across_retries():
    responses = [_resp(503, {}), _resp(200, _ok())]
    with patch(POST, side_effect=responses) as post, patch("adsaudit.judge.client.json.dumps", wraps=json.dumps) as dumps:
        client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 2
    assert dumps.call_count == 1
    first, second = (c.kwargs["data"] for c in post.call_args_list)
    assert first == second


def test_cached_call_rejects_nan_state(tmp_path):
    with patch(POST) as post:
        with pytest.raises(client.JevValidationError):
            client.cached_call(DiskCache(tmp_path, "jev"), float("nan"), NOUL_Q, provider="typesafe", api_key="k")
    post.assert_not_called()


# --- Regression tests: cached_call ordering and write failures ---------------


def test_cached_call_validates_questions_before_touching_the_cache(tmp_path):
    cache = MagicMock()
    with patch(POST) as post:
        with pytest.raises(client.JevValidationError):
            client.cached_call(cache, "x", {"q": {"type": "guess"}}, provider="typesafe", api_key="k")
    cache.get.assert_not_called()
    post.assert_not_called()


def test_cache_write_failure_warns_and_returns_the_paid_result(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _ok())), patch.object(cache, "put", side_effect=OSError("disk full")):
        with pytest.warns(RuntimeWarning, match="disk full"):
            result, hit = client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert hit is False
    assert result.answers == _ok()["answers"]


def test_concurrent_cached_calls_do_not_raise(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    errors = []

    def worker():
        try:
            for _ in range(25):
                client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    with patch(POST, return_value=_resp(200, _ok())):
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


# --- Regression tests: error message size -------------------------------------


def test_error_bodies_are_truncated():
    huge = "e" * 10_000
    with patch(POST, return_value=_resp(400, {"error": {"message": huge}})):
        with pytest.raises(client.JevFatalError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")
    assert len(str(info.value)) < 700


def test_mismatched_answer_dump_is_truncated():
    answers = {f"q{i}": {"type": "noul", "noul": 0.5} for i in range(2000)}
    with patch(POST, return_value=_resp(200, _with(answers=answers))):
        with pytest.raises(client.JevResponseMismatch) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k")
    assert len(str(info.value)) < 1200


# --- Regression tests: the network guard itself -------------------------------


def test_unpatched_network_call_is_refused():
    with pytest.raises(RuntimeError, match="network"):
        requests.post("https://example.invalid", timeout=1)


# --- Regression tests: question ids -------------------------------------------

Q = {"type": "noul", "instructions": "?"}


@pytest.mark.parametrize("questions", [{1: Q}, {1: Q, "a": Q}, {"": Q}, {None: Q}, {("a",): Q}])
def test_question_ids_must_be_non_empty_strings(questions, tmp_path):
    with patch(POST) as post:
        with pytest.raises(client.JevValidationError, match="question ids"):
            client.call_jev("x", questions, provider="typesafe", api_key="k")
        with pytest.raises(client.JevValidationError, match="question ids"):
            client.cached_call(DiskCache(tmp_path, "jev"), "x", questions, provider="typesafe", api_key="k")
    post.assert_not_called()


# --- Regression tests: API key hygiene ----------------------------------------

def _assert_key_not_leaked(err):
    for text in (str(err), repr(err), str(err.__cause__ or ""), repr(err.__cause__ or "")):
        assert SECRET not in text
        for fragment in ("test-fake", "not-real", "real-0123"):
            assert fragment not in text


@pytest.mark.parametrize(
    "bad_key",
    [
        pytest.param(SECRET + "\n", id="trailing-newline"),
        pytest.param(" " + SECRET, id="leading-space"),
        pytest.param("“" + SECRET + "”", id="smart-quotes"),
        pytest.param(SECRET[:6] + "\t" + SECRET[6:], id="tab-inside"),
        pytest.param(SECRET + "\x7f", id="delete-char"),
    ],
)
def test_invalid_key_characters_are_an_auth_error(bad_key):
    sleeps = []
    with patch(POST) as post:
        with pytest.raises(client.JevAuthError, match="invalid characters") as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=bad_key, sleep=sleeps.append)
    post.assert_not_called()
    assert sleeps == []
    _assert_key_not_leaked(info.value)


def test_invalid_key_from_env_is_an_auth_error(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", SECRET + "\n")
    with patch(POST) as post:
        with pytest.raises(client.JevAuthError, match="invalid characters") as info:
            client.call_jev("x", NOUL_Q, provider="typesafe")
    post.assert_not_called()
    _assert_key_not_leaked(info.value)


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.InvalidHeader(f"Invalid return character or leading space in header: Authorization: Bearer {SECRET}"),
        UnicodeEncodeError("latin-1", f"Bearer {SECRET}", 7, 8, "ordinal not in range(256)"),
    ],
)
def test_header_errors_from_requests_never_echo_the_key(exc):
    sleeps = []
    with patch(POST, side_effect=exc) as post:
        with pytest.raises(client.JevAuthError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    assert post.call_count == 1
    assert sleeps == []
    _assert_key_not_leaked(info.value)
    assert info.value.__context__ is None and info.value.__cause__ is None


# --- Regression tests: argument checks ------------------------------------------


@pytest.mark.parametrize("provider", ["", "acme", "TypeSafe"])
def test_unknown_provider_strings_are_fatal(provider):
    with pytest.raises(client.JevFatalError, match="Unknown Jev provider"):
        client.resolve_provider(provider)


@pytest.mark.parametrize("provider", [1, ["typesafe"], b"typesafe"])
def test_non_string_provider_is_a_value_error(provider):
    with pytest.raises(ValueError, match="provider"):
        client.resolve_provider(provider)


# --- Regression tests: deep nesting -------------------------------------------------


# json.dumps's depth limit varies by Python version and platform (3.14 copes with 100k levels),
# so these tests make it raise RecursionError directly.
DUMPS = "adsaudit.judge.client.json.dumps"


def test_deeply_nested_state_is_a_validation_error():
    with patch(POST) as post, patch(DUMPS, side_effect=RecursionError("maximum recursion depth exceeded")):
        with pytest.raises(client.JevValidationError):
            client.call_jev([[["deep"]]], NOUL_Q, provider="typesafe", api_key="k")
    post.assert_not_called()


def test_deeply_nested_state_is_a_validation_error_when_cached(tmp_path):
    with patch(POST) as post, patch(DUMPS, side_effect=RecursionError("maximum recursion depth exceeded")):
        with pytest.raises(client.JevValidationError):
            client.cached_call(DiskCache(tmp_path, "jev"), [[["deep"]]], NOUL_Q, provider="typesafe", api_key="k")
    post.assert_not_called()


# --- Regression tests: which statuses are retried ---------------------------------


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504, 529])
def test_retried_statuses(status):
    with patch(POST, side_effect=[_resp(status, {}), _resp(200, _ok())]):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert result.attempts == 2


@pytest.mark.parametrize("status", [400, 404, 408, 409, 501])
def test_not_retried_statuses_are_fatal(status):
    with patch(POST, return_value=_resp(status, {})) as post:
        with pytest.raises(client.JevFatalError):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 1


# --- Regression tests: the key is redacted from server and network errors ----


def _echo(message):
    """An error body in both providers' shapes that quotes the given text."""
    return {"detail": {"message": message}, "error": {"message": message}}


@pytest.mark.parametrize(
    "status, expected",
    [(401, client.JevAuthError), (403, client.JevAuthError), (400, client.JevFatalError), (422, client.JevValidationError)],
)
def test_fatal_status_bodies_never_echo_the_key(status, expected):
    with patch(POST, return_value=_resp(status, _echo(f"key {SECRET} rejected"))):
        with pytest.raises(expected) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET, sleep=lambda s: None)
    _assert_key_not_leaked(info.value)
    assert "[redacted]" in str(info.value)


def test_transient_status_bodies_never_echo_the_key():
    with patch(POST, return_value=_resp(500, _echo(f"upstream saw {SECRET}"))):
        with pytest.raises(client.JevTransientError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET, max_retries=2, sleep=lambda s: None)
    _assert_key_not_leaked(info.value)


def test_network_errors_never_echo_the_key():
    exc = requests.exceptions.ConnectionError(f"proxy said Authorization: Bearer {SECRET}")
    with patch(POST, side_effect=exc):
        with pytest.raises(client.JevTransientError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET, max_retries=2, sleep=lambda s: None)
    _assert_key_not_leaked(info.value)


def test_key_is_redacted_before_truncation():
    body = _resp(400, None)
    body.json.side_effect = ValueError("not json")
    body.text = "x" * 490 + SECRET + "y" * 100
    with patch(POST, return_value=body):
        with pytest.raises(client.JevFatalError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET)
    _assert_key_not_leaked(info.value)


def test_json_escaped_key_is_redacted():
    key = 'test-fake-key-"not-real"-\\0123'
    body = _resp(400, None)
    body.json.side_effect = ValueError("not json")
    body.text = json.dumps({"echo": key})
    with patch(POST, return_value=body):
        with pytest.raises(client.JevFatalError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=key)
    assert "not-real" not in str(info.value)


def test_model_and_answer_echoes_are_redacted():
    with patch(POST, return_value=_resp(200, _ok(f"jev-{SECRET}"))):
        with pytest.raises(client.JevModelMismatch) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET)
    _assert_key_not_leaked(info.value)
    with patch(POST, return_value=_resp(200, _with(answers={"q": {"type": "choice", "echo": SECRET}}))):
        with pytest.raises(client.JevResponseMismatch) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET)
    _assert_key_not_leaked(info.value)


# --- Regression tests: the key stays out of frame locals ----------------------


def _client_frame_locals(err):
    tb = err.__traceback__
    found = []
    while tb is not None:
        frame = tb.tb_frame
        if frame.f_code.co_filename == client.__file__:
            found.append((frame.f_code.co_name, dict(frame.f_locals)))
        tb = tb.tb_next
    return found


def _assert_no_key_in_locals(err):
    frames = _client_frame_locals(err)
    assert frames, "expected at least one client frame in the traceback"
    for name, local_vars in frames:
        for var, value in local_vars.items():
            assert value != SECRET, f"{name}.{var} holds the key"
            assert "not-real" not in repr(value), f"{name}.{var} exposes the key in its repr"


def test_key_not_in_call_jev_frame_locals():
    with patch(POST, side_effect=requests.exceptions.Timeout("slow")):
        with pytest.raises(client.JevTransientError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=SECRET, max_retries=2, sleep=lambda s: None)
    _assert_no_key_in_locals(info.value)


def test_key_not_in_frame_locals_from_env(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", SECRET)
    with patch(POST, return_value=_resp(401, _echo("no"))):
        with pytest.raises(client.JevAuthError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe")
    _assert_no_key_in_locals(info.value)


def test_key_not_in_cached_call_frame_locals(tmp_path):
    with patch(POST, side_effect=requests.exceptions.Timeout("slow")):
        with pytest.raises(client.JevTransientError) as info:
            client.cached_call(
                DiskCache(tmp_path, "jev"), "x", NOUL_Q, provider="typesafe", api_key=SECRET,
                max_retries=2, sleep=lambda s: None,
            )
    names = [name for name, _ in _client_frame_locals(info.value)]
    assert "cached_call" in names and "call_jev" in names
    _assert_no_key_in_locals(info.value)


def test_secret_wrapper_hides_its_value():
    secret = client._Secret(SECRET)
    assert SECRET not in repr(secret) and SECRET not in str(secret) and SECRET not in f"{secret}"
    assert secret.reveal() == SECRET


# --- Regression tests: timeout and question-id messages --------------------------


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True, "30", None, (5, 30)])
def test_bad_timeout_is_rejected(timeout):
    with patch(POST) as post:
        with pytest.raises(ValueError, match="timeout"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", timeout=timeout)
    post.assert_not_called()


@pytest.mark.parametrize("timeout", [0.5, 30])
def test_good_timeout_is_passed_through(timeout):
    with patch(POST, return_value=_resp(200, _ok())) as post:
        client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", timeout=timeout)
    assert post.call_args.kwargs["timeout"] == timeout


def test_bad_question_id_message_names_the_type_not_the_value():
    with pytest.raises(client.JevValidationError) as info:
        client.validate_questions({("sensitive-value",): Q})
    assert "tuple" in str(info.value)
    assert "sensitive-value" not in str(info.value)


# --- Regression tests: the key is wrapped before any check can raise ----------


def _assert_no_key_in_captured_locals(err):
    summary = traceback.TracebackException(type(err), err, err.__traceback__, capture_locals=True)
    client_frames = [f for f in summary.stack if f.filename == client.__file__]
    assert client_frames, "expected at least one client frame in the traceback"
    for frame in client_frames:
        for name, value_repr in (frame.locals or {}).items():
            for fragment in (SECRET, "test-fake", "not-real", "real-0123"):
                assert fragment not in value_repr, f"{frame.name}.{name} exposes the key"


EARLY_ERRORS = [
    pytest.param({"max_retries": 0}, NOUL_Q, "typesafe", ValueError, id="bad-max-retries"),
    pytest.param({"timeout": -1}, NOUL_Q, "typesafe", ValueError, id="bad-timeout"),
    pytest.param({}, {"q": {"type": "guess"}}, "typesafe", client.JevValidationError, id="bad-questions"),
    pytest.param({}, NOUL_Q, "acme", client.JevFatalError, id="unknown-provider"),
]


@pytest.mark.parametrize("extra, questions, provider, expected", EARLY_ERRORS)
def test_early_errors_in_call_jev_never_capture_the_key(extra, questions, provider, expected):
    with patch(POST) as post:
        with pytest.raises(expected) as info:
            client.call_jev("x", questions, provider=provider, api_key=SECRET, **extra)
    post.assert_not_called()
    _assert_no_key_in_captured_locals(info.value)


@pytest.mark.parametrize("extra, questions, provider, expected", EARLY_ERRORS)
def test_early_errors_in_cached_call_never_capture_the_key(extra, questions, provider, expected, tmp_path):
    with patch(POST) as post:
        with pytest.raises(expected) as info:
            client.cached_call(
                DiskCache(tmp_path, "jev"), "x", questions, provider=provider, api_key=SECRET, **extra
            )
    post.assert_not_called()
    _assert_no_key_in_captured_locals(info.value)


def test_env_key_is_used_when_no_key_is_passed(monkeypatch):
    monkeypatch.setenv("TYPESAFE_API_KEY", SECRET)
    with patch(POST, return_value=_resp(200, _ok())) as post:
        client.call_jev("x", NOUL_Q, provider="typesafe", api_key="")
    assert post.call_args.kwargs["headers"]["Authorization"] == f"Bearer {SECRET}"


# --- Regression tests: more echoed forms of the key are redacted ----------------

ODD_KEY = "test-fake+key/not=real'0123"


@pytest.mark.parametrize(
    "echo",
    [
        pytest.param(ODD_KEY, id="raw"),
        pytest.param(urllib.parse.quote(ODD_KEY, safe=""), id="url-quoted"),
        pytest.param(urllib.parse.quote_plus(ODD_KEY), id="quote-plus"),
        pytest.param(ODD_KEY.replace("\\", "\\\\").replace("'", "\\'"), id="single-quote-escaped"),
        pytest.param(json.dumps(ODD_KEY)[1:-1].replace("/", "\\/"), id="json-slash-escaped"),
    ],
)
def test_encoded_echoes_of_the_key_are_redacted(echo):
    body = _resp(400, None)
    body.json.side_effect = ValueError("not json")
    body.text = f"rejected credential {echo} for this route"
    with patch(POST, return_value=body):
        with pytest.raises(client.JevFatalError) as info:
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key=ODD_KEY)
    assert echo not in str(info.value)
    assert "[redacted]" in str(info.value)


# --- Regression tests: timeout overflow ------------------------------------------


def test_huge_int_timeout_is_a_value_error():
    with patch(POST) as post:
        with pytest.raises(ValueError, match="timeout"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", timeout=10**400)
    post.assert_not_called()
