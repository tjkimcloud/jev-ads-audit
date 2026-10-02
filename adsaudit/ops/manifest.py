"""Run manifest: every run records what produced it, so any reported number traces back to its run."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from adsaudit import __version__


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_run_id() -> str:
    # Microseconds keep IDs ordered even when runs start within the same second.
    return f"{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:6]}"


def code_version() -> str:
    """Package version plus the git commit when running from a clone."""
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        return f"{__version__}+{sha}"
    except (OSError, subprocess.CalledProcessError):
        return __version__


def start_run(conn: sqlite3.Connection, workspace: str, kind: str, manifest: dict) -> str:
    run_id = new_run_id()
    conn.execute(
        "INSERT INTO runs (run_id, workspace, kind, status, started_at, code_version, manifest) "
        "VALUES (?, ?, ?, 'running', ?, ?, ?)",
        (run_id, workspace, kind, utc_now(), code_version(), json.dumps(manifest, sort_keys=True)),
    )
    conn.commit()
    return run_id


def finish_run(conn: sqlite3.Connection, run_id: str, status: str) -> None:
    conn.execute(
        "UPDATE runs SET status = ?, finished_at = ? WHERE run_id = ?",
        (status, utc_now(), run_id),
    )
    conn.commit()


def latest_runs(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT run_id, kind, status, started_at, finished_at FROM runs ORDER BY run_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
