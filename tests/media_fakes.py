"""Test doubles for the media stage: a fake DNS resolver, a fake HTTP transport, a fake clock,
and Pillow-made images. Nothing here touches the network."""

from __future__ import annotations

import io
from dataclasses import dataclass, field

from PIL import Image

PUBLIC_IP = "8.8.8.8"  # a globally routable address; never contacted (the transport is fake)


def image_bytes(size=(600, 400), fmt="PNG", color=(200, 30, 30), mode="RGB") -> bytes:
    buf = io.BytesIO()
    Image.new(mode, size, color).save(buf, format=fmt)
    return buf.getvalue()


class FakeResolver:
    """host -> list of IP strings. Unknown hosts resolve to PUBLIC_IP."""

    def __init__(self, table: dict[str, list[str]] | None = None):
        self.table = table or {}
        self.calls: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        self.calls.append(host)
        if host in self.table:
            value = self.table[host]
            if isinstance(value, Exception):
                raise value
            return value
        return [PUBLIC_IP]


@dataclass
class FakeResponse:
    status: int = 200
    headers: dict = field(default_factory=dict)
    chunks: list[bytes] = field(default_factory=list)
    closed: bool = False
    read_bytes: int = 0

    def iter_chunks(self, size: int):
        for chunk in self.chunks:
            self.read_bytes += len(chunk)
            yield chunk

    def close(self):
        self.closed = True


class FakeTransport:
    """(host, path_with_query) -> FakeResponse factory or exception. Records every request."""

    def __init__(self, routes: dict | None = None):
        self.routes = routes or {}
        self.requests = []
        self.responses = []

    def add_image(self, host, path, data, content_type="image/png"):
        self.routes[(host, path)] = lambda: FakeResponse(200, {"content-type": content_type}, [data])

    def __call__(self, req):
        self.requests.append(req)
        route = self.routes.get((req.host, req.target))
        if route is None:
            resp = FakeResponse(404, {"content-type": "text/html"}, [b"not found"])
        elif isinstance(route, Exception):
            raise route
        else:
            resp = route()
        self.responses.append(resp)
        return resp


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
