"""Run manifest: every run records what produced it, so any reported number traces back to its run."""

from __future__ import annotations

import functools
import json
import sqlite3
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import adsaudit
from adsaudit import __version__

# The clone root when running from source: the directory holding the `adsaudit` package.
_REPO_ROOT = Path(adsaudit.__file__).resolve().parent.parent


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_run_id() -> str:
    # Microseconds keep IDs ordered even when runs start within the same second.
    return f"{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:6]}"


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=_REPO_ROOT, capture_output=True, text=True, check=True, timeout=2
    ).stdout.strip()


@functools.cache
def code_version() -> str:
    """Package version plus `git describe` (commit, `-dirty` if modified) when running from a clone.

    Git output is only trusted when the enclosing repo's top level is this package's own repo
    root, so an install nested inside some other git checkout doesn't report that repo's commit.
    """
    try:
        if Path(_git("rev-parse", "--show-toplevel")).resolve() != _REPO_ROOT:
            return __version__
        return f"{__version__}+{_git('describe', '--always', '--dirty', '--abbrev=12')}"
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return __version__


# Resolve once at import, so the git subprocess never runs mid-run or inside a transaction.
code_version()


def start_run(conn: sqlite3.Connection, workspace: str, kind: str, manifest: dict) -> str:
    run_id = new_run_id()
    conn.execute(
        "INSERT INTO runs (run_id, workspace, kind, status, started_at, code_version, manifest) "
        "VALUES (?, ?, ?, 'running', ?, ?, ?)",
        (run_id, workspace, kind, utc_now(), code_version(), json.dumps(manifest, sort_keys=True)),
    )
    return run_id


def finish_run(conn: sqlite3.Connection, run_id: str, status: str) -> None:
    cur = conn.execute(
        "UPDATE runs SET status = ?, finished_at = ? WHERE run_id = ?",
        (status, utc_now(), run_id),
    )
    if cur.rowcount != 1:
        raise ValueError(f"unknown run_id {run_id!r}")


def latest_runs(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT run_id, kind, status, started_at, finished_at FROM runs ORDER BY run_id DESC LIMIT ?",
        (limit,),
    ).fetchall()
