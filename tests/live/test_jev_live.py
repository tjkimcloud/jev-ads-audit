"""Opt-in live check against the real Jev API. Costs real money (well under one cent).

Runs only with ADSAUDIT_LIVE=1 and a Jev key (TYPESAFE_API_KEY or OPENROUTER_API_KEY) in the
environment or in the repo's .env. Never runs in CI.

    ADSAUDIT_LIVE=1 uv run pytest tests/live -q -s
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from dotenv import load_dotenv

from adsaudit import cli

REPO = Path(__file__).resolve().parents[2]
ACME = REPO / "examples" / "acme"
UNITS = 3
MAX_USD = 0.01

if os.environ.get("ADSAUDIT_LIVE") == "1":
    load_dotenv(REPO / ".env")  # values go to the environment only; never printed

pytestmark = pytest.mark.skipif(
    os.environ.get("ADSAUDIT_LIVE") != "1"
    or not (os.environ.get("TYPESAFE_API_KEY") or os.environ.get("OPENROUTER_API_KEY")),
    reason="live Jev test: set ADSAUDIT_LIVE=1 and a Jev key",
)


def test_judge_three_acme_units_for_real(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)
    ws = tmp_path / "acme"
    shutil.copytree(ACME, ws)

    code = cli.main(["-w", str(ws), "run", "--stages", "normalize,elements,judge", "--limit", str(UNITS), "--yes"])
    out, err = capsys.readouterr()
    assert code == 0, err

    with closing(sqlite3.connect(ws / "audit.db")) as conn:
        run_id = conn.execute("SELECT run_id FROM runs ORDER BY run_id DESC LIMIT 1").fetchone()[0]
        cost = conn.execute("SELECT COALESCE(SUM(estimated_usd), 0) FROM costs WHERE run_id = ?", (run_id,)).fetchone()[0]
        calls, tokens = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(units), 0) FROM costs WHERE run_id = ? AND stage = 'judge'", (run_id,)
        ).fetchone()
        units, judgments, mean_ms, max_ms = conn.execute(
            "SELECT COUNT(DISTINCT unit_id), COUNT(*), AVG(latency_ms), MAX(latency_ms) FROM judgments WHERE cache_hit = 0"
        ).fetchone()

    print(
        f"\nlive Jev: {units} units, {calls} calls, {judgments} judgments, {int(tokens):,} input tokens, "
        f"${cost:.6f}, latency mean {mean_ms:.0f} ms / max {max_ms} ms"
    )
    assert units == UNITS
    assert judgments > 0
    assert 0 < cost < MAX_USD
