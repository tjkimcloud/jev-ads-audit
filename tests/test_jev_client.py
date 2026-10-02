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


def _resp(status, body):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = body
    r.text = str(body)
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
