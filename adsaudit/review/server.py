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
  - CSP `default-src 'self'; img-src 'self' data: blob:`, plus sha256 hashes for the page's one inline
    script and style (no 'unsafe-inline'), and no framing.

  - The ad's library link is only passed on when safe_http_url accepts it (http or https with a
    host, no credentials, whitespace or control characters); the page validates it again with
    `new URL`, sets it as the link's href property and opens it with rel="noopener noreferrer".

Modes: "ads" (default) shows one creative unit per screen with all its queued judgments grouped
by element; "cards" shows one judgment per screen. See adsaudit.review.queue for the order.

API (all need the token):
  GET  /api/session            mode, reviewer, capacity, progress and the session's queue
                               (cards: judgment ids; ads: [{unit_id, rows}])
  GET  /api/judgment/<id>      one current judgment: payload, question, answer, top-3, options,
                               element label and the full ad
  GET  /api/ad/<index>         ads mode: the index-th ad of the queue, its current queued
                               judgments grouped by element, and the full ad
  POST /api/review             {judgment_id, decision, corrected_answer?, note?} -> 201 {review_id}
  POST /api/confirm-all        ads mode: {index, unit_id, judgment_ids} -> 201 {confirmed: [ids]};
                               409 if unit_id isn't the ad at index; confirms only the listed
                               ids that are untouched this session and still current
  GET  /api/thumb/<sha256>     the JPEG thumbnail <ws>/media/thumbs/<sha256>.jpg, only if an asset
                               row has that sha256 and the file resolves inside media/thumbs/;
                               the page shows it through a blob: URL (hence img-src blob:)

The ad and judgment JSON carry `thumb`: the sha256 of the unit's first current non-logo asset
with a thumbnail, or null. Payload strings "img-<sha256>" are image refs the page also shows.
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
import threading
import unicodedata
import webbrowser
from collections.abc import Callable, Collection, Mapping
from contextlib import closing
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import connect, open_db, transaction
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
from adsaudit.review.queue import (
    SECONDS_PER_JUDGMENT,
    SECONDS_PER_ROW,
    AdItem,
    ad_capacity,
    build_ad_queue,
    build_queue,
    capacity,
)

HOST = "127.0.0.1"
TOKEN_HEADER = "X-Adsaudit-Token"
CSP_BASE = "default-src 'self'; img-src 'self' data: blob:"
MAX_BODY = 64 * 1024
MAX_NOTE = 2000
MAX_REVIEWER = 100
DECISIONS = ("confirm", "correct", "skip")
_JUDGMENT_PATH = re.compile(r"^/api/judgment/([1-9][0-9]{0,18})$")
_AD_PATH = re.compile(r"^/api/ad/(0|[1-9][0-9]{0,8})$")
_THUMB_PATH = re.compile(r"^/api/thumb/([0-9a-f]{64})$")
MAX_THUMB = 4 * 1024 * 1024
MODES = ("ads", "cards")
MAX_URL = 2048
MAX_ID = 2**63 - 1  # SQLite INTEGER PRIMARY KEY range
log = logging.getLogger(__name__)
_REVIEW_KEYS = {"judgment_id", "decision", "corrected_answer", "note"}
_CONFIRM_ALL_KEYS = {"index", "unit_id", "judgment_ids"}
MAX_CONFIRM_IDS = 1000

# What each element shows Jev, in a reviewer's words.
ELEMENT_LABELS = {
    "hook": "Hook \u2014 what shows in the feed before \"see more\"",
    "body": "Body \u2014 full post copy",
    "offer": "Offer \u2014 headline + button",
    "visual": "Visual \u2014 the image or video",
    "whole": "Whole ad \u2014 hook, body and offer together",
    "page": "Landing page",
    "match": "Ad vs. landing page",
    "subject": "Ad vs. your positioning",
}


_SENTENCE = re.compile(r"(?<=[.?!])\s+")
_PREAMBLE = ("The input ", "Treat every field ")


def plain_question(question_id: str, instructions: str | None) -> dict[str, str | None]:
    """A short title from the id and the one sentence of the instructions that asks the question.

    Instructions are written for Jev ("The input is ... Choose ..."); the reviewer needs only the
    ask. For a per-option question ("this pain"), the option's definition sentence is kept too.
    """
    base, _, option = question_id.partition(".")
    title = base.replace("_", " ").capitalize() + (f": {option.replace('_', ' ')}" if option else "")
    plain = None
    if isinstance(instructions, str):
        sentences = [x.strip() for x in _SENTENCE.split(" ".join(instructions.split())) if x.strip()]
        rest = [x for x in sentences if not x.startswith(_PREAMBLE)]
        if rest:
            plain = rest[0]
            nxt = rest[1] if len(rest) > 1 else ""
            if re.search(r"\bthis (pain|promise|option)\b", plain) and re.match(r"^(Pain|Promise|Option):", nxt):
                plain = f"{plain} {nxt}"
    return {"title": title, "plain": plain}


def safe_http_url(url: Any) -> str | None:
    """The URL unchanged if it is a plain absolute http(s) link, else None.

    Rejects other schemes (javascript:, data:, ...), relative and scheme-relative URLs, missing
    hosts, credentials, whitespace, control and invisible formatting characters, and URLs over
    MAX_URL characters.
    """
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        return None
    if any(c.isspace() or unicodedata.category(c).startswith("C") for c in url):
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host or "@" in parts.netloc:
        return None
    return url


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
        queue: list[int] | list[AdItem],
        port: int,
        questions: Mapping[str, Mapping[str, Any]] | None,
        mode: str = "ads",
        only_questions: Collection[str] | None = None,
    ):
        self.db_path = db_path
        self.ws_root = db_path.parent
        self.ws = ws
        self.reviewer = reviewer
        self.mode = mode
        self.queue = queue
        self.only_questions = sorted(only_questions) if only_questions is not None else None
        self.questions = dict(questions or {})
        self._lock = threading.Lock()  # guards _decisions and serializes review writes
        self._decisions: dict[int, str] = {}  # judgment id -> latest decision in this session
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

    @property
    def judgment_ids(self) -> list[int]:
        if self.mode == "ads":
            return [j for item in self.queue for j in item.judgment_ids]  # type: ignore[union-attr]
        return list(self.queue)  # type: ignore[arg-type]

    @property
    def ad_count(self) -> int:
        return len(self.queue) if self.mode == "ads" else 0

    def session(self) -> dict:
        ids = self.judgment_ids
        with self._lock:
            reviewed = sum(1 for j in ids if j in self._decisions)
            ads = self.mode == "ads"
            resume = next(
                (i for i, a in enumerate(self.queue) if any(j not in self._decisions for j in a.judgment_ids)),  # type: ignore[union-attr]
                len(self.queue),
            ) if ads else None
        return {
            "mode": self.mode,
            "workspace": self.ws.name,
            "reviewer": self.reviewer,
            "capacity": ad_capacity(self.ws) if ads else capacity(self.ws),
            "seconds_per_row": SECONDS_PER_ROW if ads else SECONDS_PER_JUDGMENT,
            "questions": self.only_questions,
            "queue": [{"unit_id": a.unit_id, "rows": len(a.judgment_ids)} for a in self.queue] if ads else self.queue,  # type: ignore[union-attr]
            "total": len(ids),
            "reviewed": reviewed,
            "resume": resume,
        }

    def _current(self, conn: sqlite3.Connection, judgment_id: int) -> sqlite3.Row | None:
        return conn.execute(
            f"SELECT * FROM ({CURRENT_JUDGMENTS_SQL}) WHERE judgment_id = ?", (judgment_id,)
        ).fetchone()

    def _question(self, question_id: str) -> tuple[str | None, Any]:
        q = self.questions.get(question_id) or {}
        instructions = q.get("instructions")
        return (instructions if isinstance(instructions, str) else None), q.get("criteria")

    def _full_ad(self, conn: sqlite3.Connection, variant_id: str) -> dict | None:
        """The variant's whole copy as collected, so the reviewer can see past a cut hook."""
        r = conn.execute(
            "SELECT v.headline, v.body, v.description, v.cta_text, a.record_id, a.platform, a.format, a.brand, "
            "a.library_url FROM variants v JOIN ads a ON a.record_id = v.record_id WHERE v.variant_id = ?",
            (variant_id,),
        ).fetchone()
        if r is None:
            return None
        return {
            "brand": r["brand"], "platform": r["platform"], "format": r["format"], "record_id": r["record_id"],
            "headline": r["headline"], "body": r["body"], "description": r["description"], "cta": r["cta_text"],
            "library_url": safe_http_url(r["library_url"]),
        }

    @staticmethod
    def _unit_thumb(conn: sqlite3.Connection, unit_id: str) -> str | None:
        """The sha256 of the unit's first current non-logo asset with a thumbnail (unit = variant)."""
        r = conn.execute(
            "SELECT sha256 FROM current_assets WHERE variant_id = ? AND kind != 'logo' "
            "AND thumb_path IS NOT NULL AND sha256 IS NOT NULL ORDER BY position, asset_id LIMIT 1",
            (unit_id,),
        ).fetchone()
        return r["sha256"] if r is not None else None

    def thumb(self, sha256: str) -> bytes | None:
        """The thumbnail bytes for an asset's sha256, or None. The path is built from the validated
        hex digest (never from the database) and must resolve, symlinks followed, to a regular file
        directly inside <ws>/media/thumbs/."""
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            return None
        with closing(self.open_db()) as conn:
            known = conn.execute("SELECT 1 FROM assets WHERE sha256 = ? LIMIT 1", (sha256,)).fetchone()
        if known is None:
            return None
        thumbs = (self.ws_root / "media" / "thumbs").resolve()
        try:
            path = (thumbs / f"{sha256}.jpg").resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if path.parent != thumbs or not path.is_file() or path.stat().st_size > MAX_THUMB:
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    @staticmethod
    def _truncated(facts: str | None) -> bool:
        try:
            value = json.loads(facts) if facts else None
        except ValueError:
            return False
        return isinstance(value, dict) and value.get("truncated") is True

    def _row(self, row: sqlite3.Row) -> dict:
        """One judgment as a reviewable row: question, Jev's answer and the options."""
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
        with self._lock:
            decision = self._decisions.get(row["judgment_id"])
        return {
            "judgment_id": row["judgment_id"],
            "element": row["element"],
            "question_id": row["question_id"],
            "routed_to": row["routed_to"],
            "type": question_type(answer),
            "question": {"instructions": instructions, **plain_question(row["question_id"], instructions)},
            "answer": {
                "label": jev_label(answer),
                "confidence": row["confidence"],
                "top": top_probabilities(answer, 3),
            },
            "options": opts,
            "session_decision": decision,
        }

    def judgment(self, judgment_id: int) -> dict | None:
        with closing(self.open_db()) as conn:
            row = self._current(conn, judgment_id)
            if row is None:
                return None
            reviews = conn.execute(
                "SELECT decision, reviewer, at FROM reviews WHERE judgment_id = ? ORDER BY review_id",
                (judgment_id,),
            ).fetchall()
            facts = conn.execute(
                "SELECT facts FROM elements WHERE unit_id = ? AND element = ?", (row["unit_id"], row["element"])
            ).fetchone()
            full_ad = self._full_ad(conn, row["variant_id"])
            thumb = self._unit_thumb(conn, row["unit_id"])
        return {
            **self._row(row),
            "unit_id": row["unit_id"],
            "pack_version": row["pack_version"],
            "model": row["model"],
            "element_label": ELEMENT_LABELS.get(row["element"], row["element"]),
            "truncated": self._truncated(facts["facts"] if facts else None),
            "payload": json.loads(row["payload"]) if row["payload"] else None,
            "ad": {"record_id": row["record_id"], "platform": row["platform"], "format": row["format"], "brand": row["brand"]},
            "full_ad": full_ad,
            "thumb": thumb,
            "reviews": [dict(r) for r in reviews],
        }

    def _current_rows(self, conn: sqlite3.Connection, ids: list[int]) -> list[sqlite3.Row]:
        """The still-current judgments among ids, in the order of ids."""
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        found = {
            r["judgment_id"]: r
            for r in conn.execute(f"SELECT * FROM ({CURRENT_JUDGMENTS_SQL}) WHERE judgment_id IN ({marks})", ids)
        }
        return [found[j] for j in ids if j in found]

    def ad(self, index: int) -> dict | None:
        if self.mode != "ads" or not 0 <= index < len(self.queue):
            return None
        item: AdItem = self.queue[index]  # type: ignore[assignment]
        with closing(self.open_db()) as conn:
            rows = self._current_rows(conn, item.judgment_ids)
            elements = {
                r["element"]: r
                for r in conn.execute("SELECT element, variant_id, payload, facts FROM elements WHERE unit_id = ?", (item.unit_id,))
            }
            variant = next(iter(elements.values()))["variant_id"] if elements else None
            full_ad = self._full_ad(conn, variant) if variant else None
            thumb = self._unit_thumb(conn, item.unit_id)
        groups: list[dict] = []
        for row in rows:
            if not groups or groups[-1]["element"] != row["element"]:
                e = elements.get(row["element"])
                groups.append({
                    "element": row["element"],
                    "label": ELEMENT_LABELS.get(row["element"], row["element"]),
                    "payload": json.loads(row["payload"]) if row["payload"] else None,
                    "truncated": self._truncated(e["facts"] if e is not None else None),
                    "rows": [],
                })
            groups[-1]["rows"].append(self._row(row))
        return {"index": index, "unit_id": item.unit_id, "full_ad": full_ad, "thumb": thumb, "groups": groups}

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

        with self._lock, closing(self.open_db()) as conn:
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
            self._decisions[judgment_id] = decision
            return int(cur.lastrowid)

    def confirm_all(self, body: Any) -> list[int]:
        """Confirm the listed rows of one ad that are untouched this session and still current.

        The page sends the ad it shows (index and unit_id) and the judgment ids on screen, so a
        stale or mismatched page can't confirm rows the reviewer never saw. One transaction.
        """
        if not isinstance(body, dict) or set(body) != _CONFIRM_ALL_KEYS:
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"body must be a JSON object with exactly the keys {sorted(_CONFIRM_ALL_KEYS)}")
        index, unit_id, listed = body["index"], body["unit_id"], body["judgment_ids"]
        if isinstance(index, bool) or not isinstance(index, int) or index < 0:
            raise _BadRequest(HTTPStatus.BAD_REQUEST, "index must be a non-negative integer")
        if not isinstance(unit_id, str):
            raise _BadRequest(HTTPStatus.BAD_REQUEST, "unit_id must be text")
        if (
            not isinstance(listed, list)
            or len(listed) > MAX_CONFIRM_IDS
            or any(isinstance(j, bool) or not isinstance(j, int) or not 1 <= j <= MAX_ID for j in listed)
        ):
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"judgment_ids must be a list of at most {MAX_CONFIRM_IDS} judgment ids")
        if index >= len(self.queue):
            raise _BadRequest(HTTPStatus.NOT_FOUND, "no ad with that index in this session")
        item: AdItem = self.queue[index]  # type: ignore[assignment]
        if not hmac.compare_digest(unit_id.encode("utf-8", "replace"), item.unit_id.encode("utf-8", "replace")):
            raise _BadRequest(HTTPStatus.CONFLICT, "that ad is not at this index in the session; reload the page")
        if foreign := set(listed) - set(item.judgment_ids):
            raise _BadRequest(HTTPStatus.BAD_REQUEST, f"{len(foreign)} judgment id(s) are not on this ad")
        wanted_ids = set(listed)
        with self._lock, closing(self.open_db()) as conn:
            untouched = [j for j in item.judgment_ids if j in wanted_ids and j not in self._decisions]
            todo = [r["judgment_id"] for r in self._current_rows(conn, untouched)]
            at = utc_now()
            with transaction(conn):
                conn.executemany(
                    "INSERT INTO reviews (judgment_id, reviewer, decision, corrected_answer, note, at) "
                    "VALUES (?, ?, 'confirm', NULL, NULL, ?)",
                    [(j, self.reviewer, at) for j in todo],
                )
            for j in todo:
                self._decisions[j] = "confirm"
        return todo


class _Handler(BaseHTTPRequestHandler):
    server: ReviewServer
    server_version = "adsaudit-review"
    timeout = 10  # seconds a client may stay idle or trickle a body before its socket is dropped
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        pass  # quiet: paths and errors can carry untrusted text

    # -- responses ---------------------------------------------------------------------------

    def _send(
        self, status: HTTPStatus, body: bytes, content_type: str, *, csp: str | None = None, cache: str = "no-store"
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", csp or CSP_BASE)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", cache)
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
            elif path in ("/api/review", "/api/confirm-all"):
                self._error(HTTPStatus.METHOD_NOT_ALLOWED, "use POST")
            elif m := _THUMB_PATH.match(path):
                data = self.server.thumb(m.group(1))
                if data is None:
                    self._error(HTTPStatus.NOT_FOUND, "no thumbnail for that image")
                else:
                    self._send(HTTPStatus.OK, data, "image/jpeg", cache="private, max-age=300")
            elif m := _AD_PATH.match(path):
                ad = self.server.ad(int(m.group(1)))
                if ad is None:
                    self._error(HTTPStatus.NOT_FOUND, "no ad with that index in this session")
                else:
                    self._json(HTTPStatus.OK, ad)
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
        confirm_all = path == "/api/confirm-all" and self.server.mode == "ads"
        if path != "/api/review" and not confirm_all:
            missing = not path.startswith("/api/") or path == "/api/confirm-all"
            status = HTTPStatus.NOT_FOUND if missing else HTTPStatus.METHOD_NOT_ALLOWED
            self._error(status, "not found" if status == HTTPStatus.NOT_FOUND else "use GET")
            return
        try:
            body = self._read_json()
            if confirm_all:
                result: dict = {"confirmed": self.server.confirm_all(body)}
            else:
                result = {"review_id": self.server.add_review(body)}
        except _BadRequest as e:
            self._error(e.status, str(e))
            return
        except Exception as e:  # never leak details (paths, ad text) into the response
            self._internal_error(e)
            return
        self._json(HTTPStatus.CREATED, result)


def make_server(
    ws_root: Path | str,
    ws: Workspace,
    *,
    reviewer: str | None,
    port: int = 0,
    seed: int | None = None,
    questions: Mapping[str, Mapping[str, Any]] | None = None,
    mode: str = "ads",
    only_questions: Collection[str] | None = None,
    max_ads: int | None = None,
) -> ReviewServer:
    """Build (but don't start) the review server. Migrates the database and builds the queue.

    reviewer falls back to ws.digest_owner; UserError if neither is set. `questions` maps a
    question id to its resolved pack definition ({"instructions", "criteria"}) so the page can
    show the question text and option descriptions; without it, the page shows ids only.
    mode is "ads" (one ad per screen) or "cards" (one judgment per screen). only_questions keeps
    only those question ids; max_ads caps the ads in the session (stratified across brands).
    """
    if mode not in MODES:
        raise ValueError(f"mode must be one of {list(MODES)}, got {mode!r}")
    name = _check_reviewer(reviewer, ws)
    db_path = WorkspacePaths(Path(ws_root)).db
    with closing(open_db(db_path)) as conn:
        build = build_ad_queue if mode == "ads" else build_queue
        queue = build(conn, ws, seed=seed, questions=only_questions, max_ads=max_ads)
    try:
        return ReviewServer(
            db_path, ws, reviewer=name, queue=queue, port=port, questions=questions,
            mode=mode, only_questions=only_questions,
        )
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
    mode: str = "ads",
    only_questions: Collection[str] | None = None,
    max_ads: int | None = None,
    out: Callable[[str], None] = print,
) -> None:
    """Run a review session until Ctrl-C. Prints the URL (it holds the session token)."""
    server = make_server(
        ws_root, ws, reviewer=reviewer, port=port, questions=questions,
        mode=mode, only_questions=only_questions, max_ads=max_ads,
    )
    try:
        out(f"Review page: {server.url}")
        if mode == "ads":
            n, rows = server.ad_count, len(server.judgment_ids)
            out(
                f"{n} ad{'s' if n != 1 else ''} queued, {rows} answer{'s' if rows != 1 else ''} to review "
                f"(capacity {ad_capacity(ws)} answers at ~{SECONDS_PER_ROW} s each, about {-(-rows * SECONDS_PER_ROW // 60)} min). "
                "Press Ctrl-C to stop."
            )
        else:
            out(f"{len(server.queue)} judgments queued (capacity {capacity(ws)}). Press Ctrl-C to stop.")
        if open_browser:
            webbrowser.open(server.url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    finally:
        server.server_close()
