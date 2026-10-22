"""Local review page: token, Host check, CSP, JSON API and review writes."""

from __future__ import annotations

import http.client
import json
import re
import threading
from contextlib import closing
from importlib import resources

import pytest

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import connect, database
from adsaudit.errors import UserError
from adsaudit.review import server as review_server
from adsaudit.review.server import CSP_BASE, TOKEN_HEADER, make_server, serve
from tests.review_data import (
    WORKSPACE,
    add_ad,
    add_element,
    add_judgment,
    add_run,
    add_variant,
    choice_answer,
    noul_answer,
    score_answer,
)

EVIL = '<script>alert(1)</script><img src=x onerror="alert(2)"> ‮evil'
LEGEND = {"0": "vague", "1": "some", "2": "specific"}


def _ws(**overrides):
    return Workspace.model_validate({**WORKSPACE, **overrides})


@pytest.fixture
def ws_root(tmp_path):
    with database(tmp_path / "audit.db") as conn:
        add_run(conn)
        v = add_ad(conn, "linkedin:1")
        s = add_element(conn, v, "hook", {"hook_text": EVIL, "cta_text": "Book a demo"})
        ids = {
            "choice": add_judgment(
                conn, v, "hook", "hook_type",
                choice_answer("stat", {"stat": 0.6, "question": 0.25, "claim": 0.1, "other": 0.05}),
                state_sha256=s, routed_to="human",
            ),
            "noul": add_judgment(conn, v, "hook", "names_pain", noul_answer(0.8), state_sha256=s),
            "score": add_judgment(
                conn, v, "hook", "hook_specificity",
                score_answer(1.2, {"0": 0.1, "1": 0.6, "2": 0.3}, LEGEND), state_sha256=s,
            ),
            "stale": add_judgment(conn, v, "hook", "old_q", noul_answer(0.1), state_sha256="0" * 64),
        }
        old = add_variant(conn, "linkedin:1", 1, current=False)
        s_old = add_element(conn, old, "hook", {"hook_text": "Old hook"})
        ids["old_variant"] = add_judgment(conn, old, "hook", "names_pain", noul_answer(0.4), state_sha256=s_old)
    (tmp_path / "ids.json").write_text(json.dumps(ids))
    return tmp_path


@pytest.fixture
def ids(ws_root):
    return json.loads((ws_root / "ids.json").read_text())


@pytest.fixture
def srv(ws_root):
    questions = {"hook_type": {"instructions": "What kind of hook is this?", "criteria": {"stat": "A number"}}}
    server = make_server(ws_root, _ws(), reviewer="Pat Example", seed=1, questions=questions, mode="cards")
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(5)


def _request(server, method, path, *, body=None, token=True, host=None, headers=None):
    port = server.server_address[1]
    h = {"Host": host if host is not None else f"127.0.0.1:{port}"}
    if token is True:
        h[TOKEN_HEADER] = server.token
    elif token:
        h[TOKEN_HEADER] = token
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as c:
        c.request(method, path, body=data, headers=h)
        resp = c.getresponse()
        return resp.status, dict(resp.getheaders()), resp.read()


def _reviews(ws_root):
    with closing(connect(ws_root / "audit.db")) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM reviews ORDER BY review_id")]


def test_binds_loopback_and_url_carries_token_in_fragment(srv):
    host, port = srv.server_address
    assert host == "127.0.0.1" and port > 0
    assert srv.url == f"http://127.0.0.1:{port}/#token={srv.token}"
    assert len(srv.token) >= 32


def test_tokens_differ_per_session(ws_root):
    a = make_server(ws_root, _ws(), reviewer="Pat Example")
    b = make_server(ws_root, _ws(), reviewer="Pat Example")
    try:
        assert a.token != b.token
    finally:
        a.server_close()
        b.server_close()


def test_index_served_with_strict_headers(srv):
    status, headers, body = _request(srv, "GET", "/", token=False)
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    csp = headers["Content-Security-Policy"]
    assert csp.startswith(CSP_BASE)
    assert CSP_BASE == "default-src 'self'; img-src 'self' data: blob:"
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"
    assert b"<html" in body


def test_csp_hashes_match_inline_script_and_style(srv):
    import base64
    import hashlib

    _, headers, body = _request(srv, "GET", "/", token=False)
    html = body.decode()
    csp = headers["Content-Security-Policy"]
    for tag in ("script", "style"):
        blocks = re.findall(rf"<{tag}>(.*?)</{tag}>", html, re.S)
        assert len(blocks) == 1
        digest = base64.b64encode(hashlib.sha256(blocks[0].encode()).digest()).decode()
        assert f"'sha256-{digest}'" in csp


@pytest.mark.parametrize("token", [False, "wrong-token", ""])
def test_api_rejects_missing_or_wrong_token(srv, token):
    status, _, _ = _request(srv, "GET", "/api/session", token=token)
    assert status == 403


@pytest.mark.parametrize("host", ["evil.example", "evil.example:{port}", "localhost:{port}", "127.0.0.1", "127.0.0.1:1"])
def test_rejects_wrong_host_even_with_token(srv, host):
    port = srv.server_address[1]
    for path in ("/", "/api/session"):
        status, _, _ = _request(srv, "GET", path, host=host.format(port=port))
        assert status == 403


def test_session_lists_queue(srv, ids):
    status, headers, body = _request(srv, "GET", "/api/session")
    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert headers["Cache-Control"] == "no-store"
    data = json.loads(body)
    assert data["reviewer"] == "Pat Example"
    assert data["queue"][0] == ids["choice"]  # human-routed first
    assert set(data["queue"]) == {ids["choice"], ids["noul"], ids["score"]}
    assert data["capacity"] == 135


def test_injected_html_comes_back_escaped_in_json(srv, ids):
    status, _, body = _request(srv, "GET", f"/api/judgment/{ids['choice']}")
    assert status == 200
    assert b"<" not in body and b">" not in body and b"\xe2\x80\xae" not in body
    item = json.loads(body)
    assert item["payload"]["hook_text"] == EVIL


def test_item_has_question_answer_top3_and_options(srv, ids):
    item = json.loads(_request(srv, "GET", f"/api/judgment/{ids['choice']}")[2])
    assert item["question_id"] == "hook_type"
    assert item["type"] == "choice"
    assert item["question"]["instructions"] == "What kind of hook is this?"
    assert item["answer"]["label"] == "stat"
    assert [o["key"] for o in item["answer"]["top"]] == ["stat", "question", "claim"]
    assert [o["key"] for o in item["options"]] == ["stat", "question", "claim", "other"]
    assert item["options"][0]["description"] == "A number"
    assert item["ad"] == {"record_id": "linkedin:1", "platform": "linkedin", "format": "image", "brand": "Acme Data"}

    score = json.loads(_request(srv, "GET", f"/api/judgment/{ids['score']}")[2])
    assert score["answer"]["label"] == 1
    assert score["options"][2] == {"key": 2, "label": "specific", "description": None}
    assert score["question"]["instructions"] is None


def test_non_current_or_unknown_judgment_is_404(srv, ids):
    for path in (f"/api/judgment/{ids['stale']}", f"/api/judgment/{ids['old_variant']}", "/api/judgment/9999", "/api/judgment/abc", "/api/nope"):
        assert _request(srv, "GET", path)[0] == 404


def test_post_confirm_writes_a_review(srv, ws_root, ids):
    status, _, body = _request(
        srv, "POST", "/api/review", body={"judgment_id": ids["noul"], "decision": "confirm", "note": "fine"}
    )
    assert status == 201, body
    [row] = _reviews(ws_root)
    assert row["judgment_id"] == ids["noul"]
    assert row["reviewer"] == "Pat Example"
    assert row["decision"] == "confirm"
    assert row["corrected_answer"] is None
    assert row["note"] == "fine"
    assert row["at"]
    assert json.loads(body)["review_id"] == row["review_id"]


@pytest.mark.parametrize(
    "key,corrected,stored",
    [
        ("choice", {"choice": "claim"}, {"choice": "claim"}),
        ("noul", {"noul": False}, {"noul": False}),
        ("score", {"score": 2}, {"score": 2}),
    ],
)
def test_post_correct_writes_corrected_answer(srv, ws_root, ids, key, corrected, stored):
    status, _, body = _request(
        srv, "POST", "/api/review", body={"judgment_id": ids[key], "decision": "correct", "corrected_answer": corrected}
    )
    assert status == 201, body
    [row] = _reviews(ws_root)
    assert json.loads(row["corrected_answer"]) == stored


def test_post_skip_writes_a_review(srv, ws_root, ids):
    assert _request(srv, "POST", "/api/review", body={"judgment_id": ids["score"], "decision": "skip"})[0] == 201
    assert _reviews(ws_root)[0]["decision"] == "skip"


@pytest.mark.parametrize(
    "body",
    [
        {"judgment_id": "x", "decision": "confirm"},
        {"judgment_id": 1, "decision": "approve"},
        {"decision": "confirm"},
        {"judgment_id": 1, "decision": "correct"},
        {"judgment_id": 1, "decision": "correct", "corrected_answer": {"choice": "nope"}},
        {"judgment_id": 1, "decision": "confirm", "corrected_answer": {"choice": "claim"}},
        {"judgment_id": 1, "decision": "confirm", "note": 5},
        {"judgment_id": 1, "decision": "confirm", "note": "x" * 5000},
        {"judgment_id": 1, "decision": "confirm", "reviewer": "Mallory"},
        [1, 2],
        b"{not json",
    ],
)
def test_post_rejects_bad_bodies(srv, ws_root, ids, body):
    if isinstance(body, dict) and body.get("judgment_id") == 1:
        body = {**body, "judgment_id": ids["choice"]}
    status, _, _ = _request(srv, "POST", "/api/review", body=body)
    assert status == 400
    assert _reviews(ws_root) == []


@pytest.mark.parametrize("key", ["stale", "old_variant"])
def test_post_rejects_non_current_judgment(srv, ws_root, ids, key):
    status, _, _ = _request(srv, "POST", "/api/review", body={"judgment_id": ids[key], "decision": "confirm"})
    assert status == 409
    assert _reviews(ws_root) == []


def test_post_needs_token_json_and_same_origin(srv, ws_root, ids):
    body = {"judgment_id": ids["noul"], "decision": "confirm"}
    port = srv.server_address[1]
    assert _request(srv, "POST", "/api/review", body=body, token=False)[0] == 403
    assert _request(srv, "POST", "/api/review", body=body, headers={"Content-Type": "text/plain"})[0] == 415
    assert _request(srv, "POST", "/api/review", body=body, headers={"Origin": "http://evil.example"})[0] == 403
    assert _request(srv, "POST", "/api/review", body=body, headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 201
    assert len(_reviews(ws_root)) == 1


def test_post_body_size_limit(srv, ws_root, ids):
    big = json.dumps({"judgment_id": ids["noul"], "decision": "confirm", "pad": "x" * 70_000}).encode()
    assert _request(srv, "POST", "/api/review", body=big)[0] == 413
    assert _reviews(ws_root) == []


def test_writes_are_post_only(srv):
    assert _request(srv, "GET", "/api/review")[0] == 405
    assert _request(srv, "POST", "/api/session", body={})[0] == 405
    assert _request(srv, "PUT", "/api/review", body={})[0] in (405, 501)


def test_reviewer_falls_back_to_digest_owner_and_is_required(ws_root):
    server = make_server(ws_root, _ws(), reviewer=None)
    try:
        assert server.reviewer == "Pat Example"
    finally:
        server.server_close()
    for reviewer in ("", "   ", None, "Pat\x1bExample", "Pat‮Example", "x" * 101):
        with pytest.raises(UserError):
            make_server(ws_root, _ws(digest_owner=None), reviewer=reviewer)


def test_serve_prints_url_opens_browser_and_stops_on_ctrl_c(ws_root, monkeypatch):
    opened, lines = [], []
    monkeypatch.setattr(review_server.webbrowser, "open", lambda url: opened.append(url) or True)

    def interrupt(self, *a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(review_server.ReviewServer, "serve_forever", interrupt)
    serve(ws_root, _ws(), reviewer="Pat Example", out=lines.append)
    assert len(opened) == 1 and opened[0].startswith("http://127.0.0.1:")
    assert any(opened[0] in line for line in lines)

    opened.clear()
    serve(ws_root, _ws(), reviewer="Pat Example", open_browser=False, out=lines.append)
    assert opened == []


def test_index_html_uses_no_html_injection_apis():
    html = resources.files("adsaudit.review").joinpath("static/index.html").read_text(encoding="utf-8")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "document.write", "Function(", "srcdoc"):
        assert banned not in html, banned
    assert "textContent" in html
    assert "unicode-bidi: isolate" in html
    assert not re.search(r"(https?:)?//[a-z0-9.-]+\.[a-z]{2,}", html, re.I), "no external URLs or CDNs"
    assert "style=" not in html  # inline style attributes would need 'unsafe-inline'
    assert not re.search(r"\son[a-z]+=", html), "no inline event handlers"


def test_server_is_threaded_with_daemon_threads_and_handler_timeout(srv):
    from http.server import ThreadingHTTPServer

    assert isinstance(srv, ThreadingHTTPServer)
    assert srv.daemon_threads is True
    assert review_server._Handler.timeout == 10


def test_idle_and_slow_clients_do_not_block_other_requests(srv, ids):
    import socket
    import time

    port = srv.server_address[1]
    idle = socket.create_connection(("127.0.0.1", port), timeout=5)  # connects, sends nothing
    slow = socket.create_connection(("127.0.0.1", port), timeout=5)  # promises 100 bytes, sends 1
    try:
        slow.sendall(
            (
                f"POST /api/review HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n{TOKEN_HEADER}: {srv.token}\r\n"
                "Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{"
            ).encode()
        )
        started = time.monotonic()
        status, _, _ = _request(srv, "GET", "/api/session")
        assert status == 200
        assert time.monotonic() - started < 2
    finally:
        idle.close()
        slow.close()


@pytest.mark.parametrize("jid", ["9223372036854775807", "9223372036854775808", "99999999999999999999", "0"])
def test_judgment_id_is_bounded(srv, jid):
    assert _request(srv, "GET", f"/api/judgment/{jid}")[0] == 404


def test_post_judgment_id_out_of_range_is_400(srv, ws_root):
    for jid in (0, -1, 2**63):
        assert _request(srv, "POST", "/api/review", body={"judgment_id": jid, "decision": "confirm"})[0] == 400
    assert _reviews(ws_root) == []


def test_unexpected_errors_return_json_500_without_details(srv, ids, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("secret detail /Users/someone/path")

    monkeypatch.setattr(review_server.ReviewServer, "judgment", boom)
    monkeypatch.setattr(review_server.ReviewServer, "add_review", boom)
    status, headers, body = _request(srv, "GET", f"/api/judgment/{ids['choice']}")
    assert status == 500 and headers["Content-Type"] == "application/json"
    assert b"secret" not in body and b"Traceback" not in body
    status, _, body = _request(srv, "POST", "/api/review", body={"judgment_id": ids["choice"], "decision": "confirm"})
    assert status == 500 and b"secret" not in body and "error" in json.loads(body)


def test_index_html_answer_label_isolated_and_enter_respects_focused_buttons():
    html = resources.files("adsaudit.review").joinpath("static/index.html").read_text(encoding="utf-8")
    assert "$('answer').replaceChildren(text('span'" in html
    # Enter on a focused control is that control's own click (behaviour tested in test_review_ad_view).
    assert "const action = keyAction(state.mode, ev);" in html
