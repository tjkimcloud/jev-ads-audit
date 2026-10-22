import shutil
from pathlib import Path

import pytest
import requests

from adsaudit import cli
from adsaudit.config.loader import load_workspace
from adsaudit.config.resolve import library_url, resolve_ids, set_verified
from adsaudit.config.schema import PlatformId
from adsaudit.errors import UserError

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"

BLOCK = """\
name: x  # keep me
brands:
  - name: Globex Leads   # a competitor
    role: competitor
    ids:
      meta:
        - id: "100000000000002"
          kind: page   # their main page
      google:
        - {id: "AR00000000000000000002", kind: legal_entity}
        - {id: "AR00000000000000000009", kind: legal_entity, verified: false}
"""


def test_set_verified_adds_the_key_to_a_block_mapping_and_keeps_comments():
    out = set_verified(BLOCK, "Globex Leads", "meta", "100000000000002")
    assert '          kind: page   # their main page\n          verified: true\n' in out
    assert out.replace("          verified: true\n", "") == BLOCK


def test_set_verified_adds_the_key_to_a_flow_mapping():
    out = set_verified(BLOCK, "Globex Leads", "google", "AR00000000000000000002")
    assert '{id: "AR00000000000000000002", kind: legal_entity, verified: true}' in out


def test_set_verified_flips_an_existing_false():
    out = set_verified(BLOCK, "Globex Leads", "google", "AR00000000000000000009")
    assert '{id: "AR00000000000000000009", kind: legal_entity, verified: true}' in out
    assert out.count("verified") == 1


def test_set_verified_unknown_id_is_a_user_error():
    with pytest.raises(UserError, match="not found"):
        set_verified(BLOCK, "Globex Leads", "meta", "nope")


def test_library_urls():
    assert library_url("meta", PlatformId(id="100000000000002", kind="page")).endswith("view_all_page_id=100000000000002")
    assert library_url("google", PlatformId(id="AR1", kind="legal_entity")).startswith("https://adstransparency.google.com/advertiser/AR1")
    assert "companyIds=123" in library_url("linkedin", PlatformId(id="123", kind="page"))
    assert library_url("chatgpt", PlatformId(id="X", kind="display_name")) is None


@pytest.fixture
def ws(tmp_path):
    dest = tmp_path / "acme"
    shutil.copytree(ACME, dest)
    return dest


def test_resolve_writes_verified_flags_for_confirmed_ids_only(ws):
    before = (ws / "workspace.yaml").read_text()
    answers = iter([True, False, True, True])
    asked, lines = [], []
    report = resolve_ids(ws, load_workspace(ws), ask=lambda p: asked.append(p) or next(answers), out=lines.append)
    # unverified in the Acme example: globex-leads-ai (li), Globex meta, initech-intel (li), Initech chatgpt (no library)
    assert len(asked) == 3 and len(report.confirmed) == 2 and len(report.declined) == 1
    assert report.no_library == ["Initech Intel / chatgpt / Initech Intel (display_name)"]
    reloaded = load_workspace(ws)
    flags = {(b.name, ch.value, p.id): p.verified for b in reloaded.brands for ch, ids in b.ids.items() for p in ids}
    assert flags[("Globex Leads", "linkedin", "globex-leads-ai")] is True
    assert flags[("Globex Leads", "meta", "100000000000002")] is False
    assert flags[("Initech Intel", "linkedin", "initech-intel")] is True
    after = (ws / "workspace.yaml").read_text()
    assert [line for line in before.splitlines() if line.lstrip().startswith("#")] == \
           [line for line in after.splitlines() if line.lstrip().startswith("#")]
    assert any("check: https://" in line for line in lines)


def test_resolve_cli_makes_no_network_calls(ws, capsys, monkeypatch):
    monkeypatch.delenv("ADSAUDIT_WORKSPACE", raising=False)
    monkeypatch.chdir(ws.parent)
    monkeypatch.setattr(requests.Session, "request", lambda *a, **k: pytest.fail("network call"))
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    code = cli.main(["-w", str(ws), "resolve", "--brands", "Globex Leads"])
    out = capsys.readouterr().out
    assert code == 0 and "2 confirmed" in out
    assert all(p.verified for b in load_workspace(ws).brands if b.name == "Globex Leads"
               for ids in b.ids.values() for p in ids)
