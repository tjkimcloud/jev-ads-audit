import logging

import pytest
import requests

from adsaudit.errors import UserError
from adsaudit.sources.apify import (
    ApifyAuthError,
    ApifyClient,
    ApifyError,
    ApifyRunFailed,
    ApifyTransientError,
    actor_path,
)
from tests.apify_fakes import TOKEN, FakeResponse, FakeSession, run_data


def client(session, **kw) -> ApifyClient:
    return ApifyClient(TOKEN, session=session, sleep=lambda s: None, **kw)


def test_actor_path_accepts_slash_or_tilde_and_rejects_junk():
    assert actor_path("apify/facebook-ads-scraper") == "apify~facebook-ads-scraper"
    assert actor_path("apify~facebook-ads-scraper") == "apify~facebook-ads-scraper"
    with pytest.raises(ValueError):
        actor_path("../etc/passwd")


def test_errors_are_user_errors():
    assert issubclass(ApifyError, UserError)


def test_run_actor_starts_polls_and_reads_usage():
    s = FakeSession()
    s.add("POST", "/actors/x~y/runs", FakeResponse(201, run_data("READY", usage=None)))
    s.add("GET", "/actor-runs/RUN1",
          FakeResponse(200, run_data("RUNNING", usage=None)), FakeResponse(200, run_data("SUCCEEDED", usage=0.2)),
          FakeResponse(200, run_data("SUCCEEDED", usage=0.25)))
    waits = []
    c = ApifyClient(TOKEN, session=s, sleep=waits.append)
    run = c.run_actor("x/y", {"q": 1}, max_items=40, max_total_charge_usd=0.5, timeout_s=600, memory_mb=1024)
    # the settle re-read after SUCCEEDED gives the final cost
    assert (run.id, run.status, run.dataset_id, run.usage_usd) == ("RUN1", "SUCCEEDED", "DS1", 0.25)
    assert waits == [10]
    start = s.calls[0]
    assert start.json == {"q": 1}
    assert start.params == {"maxItems": 40, "maxTotalChargeUsd": 0.5, "timeout": 600, "memory": 1024, "waitForFinish": 60}
    assert start.headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in start.url and all(TOKEN not in str(v) for v in start.params.values())
    assert start.url == "https://api.apify.com/v2/actors/x~y/runs"
    assert [c.params.get("waitForFinish") for c in s.calls[1:]] == [60, 60, 0]


def test_run_actor_skips_polling_when_the_start_already_finished():
    s = FakeSession().add("POST", "/actors/x~y/runs", FakeResponse(201, run_data("SUCCEEDED")))
    run = client(s).run_actor("x~y", {}, settle_s=0)
    assert run.status == "SUCCEEDED" and len(s.calls) == 1


def test_failed_run_raises_with_the_run_attached():
    s = FakeSession()
    s.add("POST", "/actors/x~y/runs", FakeResponse(201, run_data("RUNNING", usage=None)))
    s.add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data("FAILED", usage=0.03, message="blocked")))
    with pytest.raises(ApifyRunFailed) as e:
        client(s).run_actor("x~y", {})
    assert e.value.run.usage_usd == 0.03 and "FAILED" in str(e.value) and "blocked" in str(e.value)


def test_run_that_never_finishes_is_aborted():
    clock = iter(range(0, 10_000, 100))
    s = FakeSession()
    s.add("POST", "/actors/x~y/runs", FakeResponse(201, run_data("RUNNING", usage=None)))
    s.add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data("RUNNING", usage=0.01)))
    s.add("POST", "/actor-runs/RUN1/abort", FakeResponse(200, run_data("ABORTING", usage=0.01)))
    with pytest.raises(ApifyRunFailed) as e:
        client(s, clock=lambda: next(clock)).run_actor("x~y", {}, max_wait_s=250)
    assert "did not finish" in str(e.value)
    assert s.calls[-1].method == "POST" and s.calls[-1].url.endswith("/actor-runs/RUN1/abort")


def test_dataset_items_pages_with_offset_and_limit():
    s = FakeSession()
    s.add("GET", "/datasets/DS1/items",
          FakeResponse(200, [{"i": 0}, {"i": 1}]), FakeResponse(200, [{"i": 2}, {"i": 3}]), FakeResponse(200, [{"i": 4}]))
    items = list(client(s).dataset_items("DS1", page_size=2))
    assert [i["i"] for i in items] == [0, 1, 2, 3, 4]
    assert [(c.params["offset"], c.params["limit"]) for c in s.calls] == [(0, 2), (2, 2), (4, 2)]
    assert all(c.params["clean"] == "true" and c.params["format"] == "json" for c in s.calls)


def test_dataset_items_stops_at_the_limit():
    s = FakeSession().add("GET", "/datasets/DS1/items", FakeResponse(200, [{"i": 0}, {"i": 1}, {"i": 2}]))
    items = list(client(s).dataset_items("DS1", limit=2, page_size=10))
    assert len(items) == 2 and s.calls[0].params["limit"] == 2


def test_dataset_items_skips_non_object_items():
    s = FakeSession().add("GET", "/datasets/DS1/items", FakeResponse(200, [{"i": 0}, "junk", 3]))
    assert list(client(s).dataset_items("DS1")) == [{"i": 0}]


def test_retries_429_and_5xx_honouring_retry_after():
    waits = []
    s = FakeSession().add(
        "GET", "/actor-runs/RUN1",
        FakeResponse(429, {"error": {"message": "rate"}}, {"Retry-After": "3"}),
        FakeResponse(503, {"error": {"message": "busy"}}),
        FakeResponse(200, run_data("SUCCEEDED")),
    )
    c = ApifyClient(TOKEN, session=s, sleep=waits.append)
    assert c.get_run("RUN1").status == "SUCCEEDED"
    assert waits[0] == 3 and 1.0 <= waits[1] <= 2.0 and len(waits) == 2  # second: random in [DELAY, 2 DELAY]


def test_gives_up_after_max_retries():
    s = FakeSession().add("GET", "/actor-runs/RUN1", FakeResponse(502, {"error": {"message": "bad gateway"}}))
    with pytest.raises(ApifyTransientError):
        client(s, max_retries=3).get_run("RUN1")
    assert len(s.calls) == 3


def test_network_errors_are_retried_for_reads():
    s = FakeSession().add("GET", "/actor-runs/RUN1", requests.ConnectionError("down"), FakeResponse(200, run_data()))
    assert client(s).get_run("RUN1").status == "SUCCEEDED"


def test_a_read_timeout_on_start_is_not_retried():
    # The run may have started; starting it again could pay twice.
    s = FakeSession().add("POST", "/actors/x~y/runs", requests.ReadTimeout("slow"))
    with pytest.raises(ApifyTransientError):
        client(s).start_run("x~y", {})
    assert len(s.calls) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_are_not_retried(status):
    s = FakeSession().add("GET", "/actor-runs/RUN1", FakeResponse(status, {"error": {"message": "bad token"}}))
    with pytest.raises(ApifyAuthError):
        client(s).get_run("RUN1")
    assert len(s.calls) == 1


def test_other_4xx_is_fatal_and_quotes_the_api_message():
    s = FakeSession().add("POST", "/actors/x~y/runs", FakeResponse(400, {"error": {"type": "invalid-input", "message": "Input is not valid"}}))
    with pytest.raises(ApifyError) as e:
        client(s).start_run("x~y", {})
    assert "400" in str(e.value) and "Input is not valid" in str(e.value)


def test_token_never_appears_in_errors_or_logs(caplog):
    caplog.set_level(logging.DEBUG)
    echo = f"invalid token {TOKEN} for user"
    s = FakeSession()
    s.add("GET", "/actor-runs/A", FakeResponse(401, {"error": {"message": echo}}))
    s.add("GET", "/actor-runs/B", requests.ConnectionError(f"https://api.apify.com/?token={TOKEN}"))
    s.add("POST", "/actors/x~y/runs", FakeResponse(400, None, text=f"<html>{TOKEN}</html>"))
    c = client(s, max_retries=1)
    messages = []
    for call in (lambda: c.get_run("A"), lambda: c.get_run("B"), lambda: c.start_run("x~y", {})):
        with pytest.raises(ApifyError) as e:
            call()
        messages.append(str(e.value))
        messages.append(repr(e.value))
    assert all(TOKEN not in m for m in messages), messages
    assert TOKEN not in caplog.text
    assert TOKEN not in repr(c) and TOKEN not in str({k: v for k, v in vars(c).items() if k != "_session"})


def test_missing_or_unsafe_token_fails_before_any_request(monkeypatch):
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    with pytest.raises(ApifyAuthError) as e:
        ApifyClient.from_env(session=FakeSession())
    assert "APIFY_TOKEN" in str(e.value)
    s = FakeSession()
    with pytest.raises(ApifyAuthError):
        ApifyClient("bad token\n", session=s).get_run("RUN1")
    assert s.calls == []


def test_from_env_reads_the_token(monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN", TOKEN)
    s = FakeSession().add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data()))
    ApifyClient.from_env(session=s, sleep=lambda x: None).get_run("RUN1")
    assert s.calls[0].headers["Authorization"] == f"Bearer {TOKEN}"


def test_malformed_200_is_an_error():
    s = FakeSession().add("GET", "/actor-runs/RUN1", FakeResponse(200, None, text="not json"))
    with pytest.raises(ApifyError):
        client(s, max_retries=1).get_run("RUN1")


def test_requests_use_a_timeout():
    s = FakeSession().add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data()))
    client(s, timeout=12).get_run("RUN1")
    assert s.calls[0].timeout == 12 + 60  # read timeout covers the server-side wait
