import shutil
from pathlib import Path

import pytest
import requests

from adsaudit import cli

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.delenv("APIFY_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("network call"))
    dest = tmp_path / "acme"
    shutil.copytree(ACME, dest)
    return dest


def test_collect_dry_run_prints_the_plan_and_touches_nothing(ws, capsys):
    raw_before = sorted(p.name for p in (ws / "raw").iterdir())
    code = cli.main(["-w", str(ws), "collect", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Collect plan (pilot)" in out and "Dry run" in out
    assert "skipped, not verified: Globex Leads / linkedin / globex-leads-ai (showcase)" in out
    assert "google US: provider serpapi" in out  # no collector for serpapi yet
    assert not (ws / "audit.db").exists() and not (ws / "collect").exists()
    assert sorted(p.name for p in (ws / "raw").iterdir()) == raw_before


def test_collect_filters_by_channel_and_brand(ws, capsys):
    code = cli.main(["-w", str(ws), "collect", "--dry-run", "--channels", "meta", "--brands", "Acme Data"])
    out = capsys.readouterr().out
    assert code == 0 and "Acme Data / meta / US: up to 37 ads" in out and "linkedin" not in out


def test_collect_without_a_token_is_a_user_error(ws, capsys):
    code = cli.main(["-w", str(ws), "collect", "--yes", "--channels", "meta"])
    _, err = capsys.readouterr()
    assert code == 2 and "APIFY_TOKEN" in err
    assert not (ws / "audit.db").exists()


def test_run_accepts_collect_and_its_filters(ws, capsys):
    code = cli.main(["-w", str(ws), "run", "--stages", "collect,normalize", "--dry-run", "--channels", "linkedin"])
    assert code == 0 and "Collect plan" in capsys.readouterr().out


def test_unknown_channel_is_a_user_error(ws, capsys):
    code = cli.main(["-w", str(ws), "collect", "--dry-run", "--channels", "tiktok"])
    assert code == 2 and "unknown channel" in capsys.readouterr().err
