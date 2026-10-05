"""Local review page: a stdlib HTTP server on 127.0.0.1 with a JSON API and one static page.

Security model (every ad and page string is untrusted):
  - Binds 127.0.0.1 only, on a random free port unless one is given.
  - Host header must be exactly 127.0.0.1:<port> on every request (DNS-rebinding guard).
  - A random per-session token (in the URL fragment, so it never reaches the server log or a
    Referer) must be sent by the page's JS in the X-Adsaudit-Token header on every API call, so
    other local pages and processes without it can't read or write. Compared in constant time.
  - Writes are POST only, JSON only (Content-Type application/json, max 64 KiB), and a present
    Origin must be this server's.
  - JSON escapes <, > and & as \\u003c etc. and all non-ASCII as \\uXXXX; the page inserts text
    with textContent only, and isolates bidi text with `unicode-bidi: isolate`.
  - CSP `default-src 'self'; img-src 'self' data:`, plus sha256 hashes for the page's one inline
    script and style (no 'unsafe-inline'), and no framing.

API (all need the token):
  GET  /api/session            reviewer, capacity and the session's queue of judgment ids
  GET  /api/judgment/<id>      one current judgment: payload, question, answer, top-3, options
  POST /api/review             {judgment_id, decision, corrected_answer?, note?} -> 201 {review_id}
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import sqlite3
import unicodedata
import webbrowser
from collections.abc import Callable, Mapping
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import connect, open_db
from adsaudit.errors import UserError
from adsaudit.ops.manifest import utc_now
from adsaudit.paths import WorkspacePaths
from adsaudit.review.answers import (
    CURRENT_JUDGMENTS_SQL,
    AnswerError,
    jev_label,
    options,
    question_type,
    top_probabilities,
    validate_correction,
)
from adsaudit.review.queue import build_queue, capacity

HOST = "127.0.0.1"
TOKEN_HEADER = "X-Adsaudit-Token"
CSP_BASE = "default-src 'self'; img-src 'self' data:"
MAX_BODY = 64 * 1024
MAX_NOTE = 2000
MAX_REVIEWER = 100
DECISIONS = ("confirm", "correct", "skip")
_JUDGMENT_PATH = re.compile(r"^/api/judgment/([1-9][0-9]{0,18})$")
MAX_ID = 2**63 - 1  # SQLite INTEGER PRIMARY KEY range
log = logging.getLogger(__name__)
_REVIEW_KEYS = {"judgment_id", "decision", "corrected_answer", "note"}


def _json_bytes(obj: Any) -> bytes:
    """JSON safe to serve even if sniffed as HTML: <, >, & and all non-ASCII are \\u-escaped."""
    text = json.dumps(obj, ensure_ascii=True, allow_nan=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026").encode("ascii")


def _sha256_source(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"


def _load_index() -> tuple[bytes, str]:
    html = resources.files("adsaudit.review").joinpath("static/index.html").read_text(encoding="utf-8")
    scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
    styles = re.findall(r"<style>(.*?)</style>", html, re.S)
    csp = (
        f"{CSP_BASE}; script-src 'self' {' '.join(map(_sha256_source, scripts))}; "
        f"style-src 'self' {' '.join(map(_sha256_source, styles))}; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return html.encode("utf-8"), csp


def _check_reviewer(reviewer: str | None, ws: Workspace) -> str:
    name = (reviewer if reviewer is not None else ws.digest_owner or "").strip()
    if not name:
        raise UserError("a reviewer name is required: pass --reviewer NAME or set digest_owner in workspace.yaml")
    if len(name) > MAX_REVIEWER:
        raise UserError(f"reviewer name is longer than {MAX_REVIEWER} characters")
    if any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in name):
        raise UserError("reviewer name contains control or invisible formatting characters")
    return name


class _BadRequest(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        self.status = status
        super().__init__(message)


class ReviewServer(ThreadingHTTPServer):
    """One review session. Each request runs in its own daemon thread with its own short-lived
    database connection, so an idle or slow client can't stall the page, and Ctrl-C never waits
    on a stuck connection.

    Token lifetime: the token is created here and lives only as long as this server object. It
    appears in the printed URL, so it can linger in the terminal scrollback and in the browser's
    history (the page strips it from the address bar and keeps it in sessionStorage). Once the
    server stops it is worthless: a new session gets a new token and nothing else accepts it.
    """

    daemon_threads = True

    def __init__(
        self,
        db_path: Path,
        ws: Workspace,
        *,
        reviewer: str,
        queue: list[int],
        port: int,
        questions: Mapping[str, Mapping[str, Any]] | None,
    ):
        self.db_path = db_path
        self.ws = ws
        self.reviewer = reviewer
        self.queue = queue
        self.questions = dict(questions or {})
        self.token = secrets.token_urlsafe(32)
        self.index_html, self.csp = _load_index()
        super().__init__((HOST, port), _Handler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        return f"http://{HOST}:{self.port}/#token={self.token}"

    def open_db(self) -> sqlite3.Connection:
        return connect(self.db_path)

    # -- API ---------------------------------------------------------------------------------

    def session(self) -> dict:
        return {
            "workspace": self.ws.name,
            "reviewer": self.reviewer,
            "capacity": capacity(self.ws),
            "queue": self.queue,
        }

    def _current(self, conn: sqlite3.Connection, judgment_id: int) -> sqlite3.Row | None:
        return conn.execute(
            f"SELECT * FROM ({CURRENT_JUDGMENTS_SQL}) WHERE judgment_id = ?", (judgment_id,)
        ).fetchone()

    def _question(self, question_id: str) -> tuple[str | None, Any]:
        q = self.questions.get(question_id) or {}
        instructions = q.get("instructions")
        return (instructions if isinstance(instructions, str) else None), q.get("criteria")

    def judgment(self, judgment_id: int) -> dict | None:
        with closing(self.open_db()) as conn:
            row = self._current(conn, judgment_id)
            if row is None:
                return None
            reviews = conn.execute(
                "SELECT decision, reviewer, at FROM reviews WHERE judgment_id = ? ORDER BY review_id",
                (judgment_id,),
            ).fetchall()
        answer = json.loads(row["answer"])
        instructions, criteria = self._question(row["question_id"])
        opts = []
        for i, o in enumerate(options(answer)):
            description = None
            if isinstance(criteria, dict):
                description = criteria.get(str(o["key"]))
            elif isinstance(criteria, list) and isinstance(o["key"], int) and o["key"] < len(criteria):
                description = criteria[o["key"]]
            opts.append({**o, "description": description if isinstance(description, str) else None})
        return {
            "judgment_id": row["judgment_id"],
            "unit_id": row["unit_id"],
            "element": row["element"],
            "question_id": row["question_id"],
            "pack_version": row["pack_version"],
            "model": row["model"],
            "routed_to": row["routed_to"],
            "type": question_type(answer),
            "question": {"instructions": instructions},
            "payload": json.loads(row["payload"]) if row["payload"] else None,
            "answer": {
                "label": jev_label(answer),
                "confidence": row["confidence"],
                "top": top_probabilities(answer, 3),
            },
            "options": opts,
            "ad": {"record_id": row["record_id"], "platform": row["platform"], "format": row["format"], "brand": row["brand"]},
            "reviews": [dict(r) for r in reviews],
        }

    def add_review(self, body: Any) -> int:
        if not isinstance(body, dict):
            raise _BadRequest(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
        if extra := set(body) - _REVIEW_KEYS:
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"unexpected fields: {sorted(extra)}")
        judgment_id = body.get("judgment_id")
        if isinstance(judgment_id, bool) or not isinstance(judgment_id, int) or not 1 <= judgment_id <= MAX_ID:
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"judgment_id must be an integer from 1 to {MAX_ID}")
        decision = body.get("decision")
        if decision not in DECISIONS:
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"decision must be one of {list(DECISIONS)}")
        note = body.get("note")
        if note is not None and (not isinstance(note, str) or len(note) > MAX_NOTE):
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"note must be text of at most {MAX_NOTE} characters")
        note = note.strip() or None if note else None
        corrected = body.get("corrected_answer")
        if decision != "correct" and corrected is not None:
            raise _BadRequest(HTTPStatus.BAD_REQUEST, "corrected_answer is only allowed with decision 'correct'")

        with closing(self.open_db()) as conn:
            row = self._current(conn, judgment_id)
            if row is None:
                raise _BadRequest(HTTPStatus.CONFLICT, "judgment is unknown or no longer current")
            stored = None
            if decision == "correct":
                try:
                    stored = json.dumps(validate_correction(json.loads(row["answer"]), corrected))
                except AnswerError as e:
                    raise _BadRequest(HTTPStatus.BAD_REQUEST, str(e)) from None
            cur = conn.execute(
                "INSERT INTO reviews (judgment_id, reviewer, decision, corrected_answer, note, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (judgment_id, self.reviewer, decision, stored, note, utc_now()),
            )
            return int(cur.lastrowid)


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer
    server_version = "adsaudit-review"
    timeout = 10  # seconds a client may stay idle or trickle a body before its socket is dropped
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass  # quiet: paths and errors can carry untrusted text

    # -- responses ---------------------------------------------------------------------------

    def _send(self, status: HTTPStatus, body: bytes, content_type: str, *, csp: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", csp or CSP_BASE)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: HTTPStatus, obj: Any) -> None:
        self._send(status, _json_bytes(obj), "application/json")

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json(status, {"error": message})

    def _internal_error(self, e: Exception) -> None:
        log.warning("review server error: %s", type(e).__name__)  # the type only: messages can hold ad text
        self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal server error")

    # -- checks ------------------------------------------------------------------------------

    def _host_ok(self) -> bool:
        return self.headers.get("Host") == f"{HOST}:{self.server.port}"

    def _token_ok(self) -> bool:
        sent = self.headers.get(TOKEN_HEADER) or ""
        return hmac.compare_digest(sent.encode("utf-8", "replace"), self.server.token.encode())

    def _guard(self, *, api: bool) -> bool:
        if not self._host_ok():
            self._error(HTTPStatus.FORBIDDEN, "bad Host header")
            return False
        if api and not self._token_ok():
            self._error(HTTPStatus.FORBIDDEN, "missing or wrong session token")
            return False
        return True

    def _read_json(self) -> Any:
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise _BadRequest(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json")
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{HOST}:{self.server.port}":
            raise _BadRequest(HTTPStatus.FORBIDDEN, "cross-origin request")
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            raise _BadRequest(HTTPStatus.LENGTH_REQUIRED, "Content-Length required") from None
        if length < 0 or length > MAX_BODY:
            raise _BadRequest(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"body over {MAX_BODY} bytes")
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _BadRequest(HTTPStatus.BAD_REQUEST, "body is not valid JSON") from None

    # -- methods -----------------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        path = self.path.split("?", 1)[0]
        api = path.startswith("/api/")
        if not self._guard(api=api):
            return
        try:
            if path in ("/", "/index.html"):
                self._send(HTTPStatus.OK, self.server.index_html, "text/html; charset=utf-8", csp=self.server.csp)
            elif path == "/api/session":
                self._json(HTTPStatus.OK, self.server.session())
            elif path == "/api/review":
                self._error(HTTPStatus.METHOD_NOT_ALLOWED, "use POST")
            elif (m := _JUDGMENT_PATH.match(path)) and int(m.group(1)) <= MAX_ID:
                item = self.server.judgment(int(m.group(1)))
                if item is None:
                    self._error(HTTPStatus.NOT_FOUND, "no current judgment with that id")
                else:
                    self._json(HTTPStatus.OK, item)
            else:
                self._error(HTTPStatus.NOT_FOUND, "not found")
        except Exception as e:  # never leak details (paths, ad text) into the response
            self._internal_error(e)

    def do_POST(self) -> None:  # noqa: N802 - stdlib name
        path = self.path.split("?", 1)[0]
        if not self._guard(api=True):
            return
        if path != "/api/review":
            status = HTTPStatus.METHOD_NOT_ALLOWED if path.startswith("/api/") else HTTPStatus.NOT_FOUND
            self._error(status, "not found" if status == HTTPStatus.NOT_FOUND else "use GET")
            return
        try:
            review_id = self.server.add_review(self._read_json())
        except _BadRequest as e:
            self._error(e.status, str(e))
            return
        except Exception as e:  # never leak details (paths, ad text) into the response
            self._internal_error(e)
            return
        self._json(HTTPStatus.CREATED, {"review_id": review_id})


def make_server(
    ws_root: Path | str,
    ws: Workspace,
    *,
    reviewer: str | None,
    port: int = 0,
    seed: int | None = None,
    questions: Mapping[str, Mapping[str, Any]] | None = None,
) -> ReviewServer:
    """Build (but don't start) the review server. Migrates the database and builds the queue.

    reviewer falls back to ws.digest_owner; UserError if neither is set. `questions` maps a
    question id to its resolved pack definition ({"instructions", "criteria"}) so the page can
    show the question text and option descriptions; without it, the page shows ids only.
    """
    name = _check_reviewer(reviewer, ws)
    db_path = WorkspacePaths(Path(ws_root)).db
    with closing(open_db(db_path)) as conn:
        queue = build_queue(conn, ws, seed=seed)
    try:
        return ReviewServer(db_path, ws, reviewer=name, queue=queue, port=port, questions=questions)
    except OSError as e:
        raise UserError(f"can't start the review server on {HOST}:{port}: {e.strerror or e}") from e


def serve(
    ws_root: Path | str,
    ws: Workspace,
    *,
    reviewer: str | None,
    open_browser: bool = True,
    port: int = 0,
    questions: Mapping[str, Mapping[str, Any]] | None = None,
    out: Callable[[str], None] = print,
) -> None:
    """Run a review session until Ctrl-C. Prints the URL (it holds the session token)."""
    server = make_server(ws_root, ws, reviewer=reviewer, port=port, questions=questions)
    try:
        out(f"Review page: {server.url}")
        out(f"{len(server.queue)} judgments queued (capacity {capacity(ws)}). Press Ctrl-C to stop.")
        if open_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        server.server_close()
