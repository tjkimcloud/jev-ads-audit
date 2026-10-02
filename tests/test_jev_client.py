from unittest.mock import MagicMock, patch

import pytest

from adsaudit.cache import DiskCache
from adsaudit.judge import client

NOUL_Q = {"q": {"type": "noul", "instructions": "Does the text mention the sky?"}}
POST = "adsaudit.judge.client.requests.post"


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
    assert post.call_args.kwargs["json"]["model"] == "jev-1.13.0"
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer k"
    assert result.answers == _ok()["answers"]
    assert result.input_tokens == 120
    assert result.attempts == 1
    assert result.provider == "typesafe"


def test_openrouter_uses_its_pinned_name():
    with patch(POST, return_value=_resp(200, _ok("typesafe/jev-1.13"))) as post:
        client.call_jev("x", NOUL_Q, provider="openrouter", api_key="k")
    assert post.call_args.kwargs["json"]["model"] == "typesafe/jev-1.13"


def test_retries_on_529_then_succeeds():
    sleeps = []
    responses = [_resp(529, {"detail": {"message": "overloaded"}}), _resp(200, _ok())]
    with patch(POST, side_effect=responses):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=sleeps.append)
    assert result.attempts == 2
    assert len(sleeps) == 1


def test_gives_up_after_max_retries():
    with patch(POST, return_value=_resp(429, {"detail": {"message": "slow down"}})):
        with pytest.raises(client.JevAPIError, match="slow down"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", max_retries=3, sleep=lambda s: None)


def test_422_fails_immediately_as_a_bug():
    with patch(POST, return_value=_resp(422, {"detail": {"message": "bad body"}})) as post:
        with pytest.raises(client.JevValidationError):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 1


def test_401_is_not_retried():
    with patch(POST, return_value=_resp(401, {"detail": {"message": "bad key"}})) as post:
        with pytest.raises(client.JevAPIError, match="bad key"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 1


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
    with pytest.raises(client.JevAPIError, match="No Jev API key"):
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
]


@pytest.mark.parametrize("bad", MALFORMED_200)
def test_malformed_200_is_retried(bad):
    with patch(POST, side_effect=[bad(), _resp(200, _ok())]):
        result = client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert result.attempts == 2


@pytest.mark.parametrize("bad", MALFORMED_200)
def test_malformed_200_gives_up_as_api_error(bad):
    with patch(POST, side_effect=lambda *a, **k: bad()) as post:
        with pytest.raises(client.JevAPIError, match="Malformed"):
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
        with pytest.raises(client.JevAPIError, match="doesn't match questions"):
            client.call_jev("x", NOUL_Q, provider="typesafe", api_key="k", sleep=lambda s: None)
    assert post.call_count == 1


def test_mismatched_answers_are_never_cached(tmp_path):
    cache = DiskCache(tmp_path, "jev")
    with patch(POST, return_value=_resp(200, _with(answers={}))):
        with pytest.raises(client.JevAPIError):
            client.cached_call(cache, "x", NOUL_Q, provider="typesafe", api_key="k")
    assert not (tmp_path / "jev").exists() or not any((tmp_path / "jev").iterdir())


# --- Regression tests: cache robustness ---------------------------------------


def _overwrite_all_entries(tmp_path, content):
    entries = list((tmp_path / "jev").glob("*.json"))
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
        with pytest.raises(ValueError, match="plain JSON"):
            client.cached_call(cache, object(), NOUL_Q, provider="typesafe", api_key="k")
    post.assert_not_called()


# --- Regression tests: retry arguments and Retry-After -------------------------


@pytest.mark.parametrize("max_retries", [0, -1])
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
