"""A fake `requests` session for the Apify client: queued responses, recorded calls, no network."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import requests

TOKEN = "apify_api_FAKEFAKEFAKEFAKE1234"


class FakeResponse:
    def __init__(self, status: int = 200, body: Any = None, headers: dict | None = None, text: str | None = None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.text = text if text is not None else json.dumps(body)

    def json(self) -> Any:
        if self._body is None and self.text:
            return json.loads(self.text)
        return self._body


@dataclass
class Call:
    method: str
    url: str
    params: dict
    headers: dict
    json: Any
    timeout: Any


@dataclass
class FakeSession:
    """Routes by (method, path suffix) to a list of responses (or exceptions), consumed in order."""

    routes: dict[tuple[str, str], list] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)

    def add(self, method: str, path: str, *responses) -> "FakeSession":
        self.routes.setdefault((method, path), []).extend(responses)
        return self

    def request(self, method, url, params=None, headers=None, json=None, timeout=None):
        self.calls.append(Call(method, url, dict(params or {}), dict(headers or {}), json, timeout))
        for (m, path), queue in self.routes.items():
            if m == method and url.split("?")[0].endswith(path):
                if not queue:
                    raise AssertionError(f"no more responses for {method} {path}")
                item = queue.pop(0) if len(queue) > 1 else queue[0]
                if isinstance(item, BaseException):
                    raise item
                return item
        raise AssertionError(f"unexpected call {method} {url}")


def run_data(status="SUCCEEDED", run_id="RUN1", dataset="DS1", usage=0.012, message=None) -> dict:
    data = {"id": run_id, "status": status, "defaultDatasetId": dataset, "statusMessage": message}
    if usage is not None:
        data["usageTotalUsd"] = usage
    return {"data": data}


def actor_session(actor_path: str, items: list[dict], *, usage=0.012, status="SUCCEEDED") -> FakeSession:
    """A session where one run of `actor_path` (e.g. "x~y") succeeds and its dataset holds `items`."""
    s = FakeSession()
    s.add("POST", f"/actors/{actor_path}/runs", FakeResponse(201, run_data("RUNNING", usage=None)))
    s.add("GET", "/actor-runs/RUN1", FakeResponse(200, run_data(status, usage=usage)))
    s.add("GET", "/datasets/DS1/items", FakeResponse(200, items, {"X-Apify-Pagination-Total": str(len(items))}))
    return s


ConnectionError_ = requests.ConnectionError
