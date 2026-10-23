"""Raw variants carry Google search headlines as a list and a message ad's sender (B1-B follow-ups)."""

import json
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from adsaudit.config.loader import load_workspace
from adsaudit.db.connection import database
from adsaudit.elements.extract import Context, UnitIn, extract_unit
from adsaudit.ops.manifest import start_run
from adsaudit.records import RawVariant
from adsaudit.stages.elements import _current_units
from adsaudit.stages.normalize import normalize

ACME = Path(__file__).resolve().parent.parent / "examples" / "acme"


def test_variant_accepts_headlines_list_and_sender():
    v = RawVariant(headlines=[" Find Leads | Fast ", "", "Try Free"], sender=" Pat Example ")
    assert v.headlines == ["Find Leads | Fast", "Try Free"]  # cleaned; empty entries dropped
    assert v.sender == "Pat Example"
    assert RawVariant().headlines == [] and RawVariant().sender is None


def test_variant_headlines_must_be_a_list():
    with pytest.raises(ValidationError):
        RawVariant(headlines="one | two")


def _ad(variant: dict, fmt: str, platform: str, pid: str, lid: str) -> dict:
    return {
        "platform": platform, "library_id": lid, "advertiser": {"name": "x", "platform_id": pid},
        "format": fmt, "variants": [variant],
        "provenance": {"source": "apify", "adapter_version": "t/1", "collected_at": "2026-10-20T00:00:00Z"},
    }


def test_normalize_stores_headlines_and_sender_and_elements_read_them(tmp_path):
    root = tmp_path / "acme"
    root.mkdir()
    shutil.copy(ACME / "workspace.yaml", root / "workspace.yaml")
    raw = tmp_path / "in"
    raw.mkdir()
    (raw / "g.json").write_text(json.dumps(_ad(
        {"headlines": ["Leads | Fast", "Free Trial", "No Credit Limits"], "display_url": "acme-data.example/trial"},
        "search", "google", "AR00000000000000000001", "CR1",
    )))
    (raw / "m.json").write_text(json.dumps(_ad(
        {"body": "Hi there. Want a demo?", "sender": "Pat Example", "cta_text": "Book"},
        "message", "linkedin", "acme-data", "900",
    )))
    ws = load_workspace(root)
    with database(root / "audit.db") as conn:
        run_id = start_run(conn, ws.name, "competitor", {})
        report = normalize(conn, ws, raw, run_id, ws_root=root)
        assert report.inserted == 2, report
        row = conn.execute("SELECT headline, headlines, sender FROM variants WHERE record_id = 'google:CR1'").fetchone()
        assert row["headline"] is None and json.loads(row["headlines"]) == ["Leads | Fast", "Free Trial", "No Credit Limits"]
        msg = conn.execute("SELECT headlines, sender FROM variants WHERE record_id = 'linkedin:900'").fetchone()
        assert msg["headlines"] is None and msg["sender"] == "Pat Example"
        units = {u.record_id: u for u in _current_units(conn)}
    assert units["google:CR1"].headlines == ("Leads | Fast", "Free Trial", "No Credit Limits")
    assert units["linkedin:900"].sender == "Pat Example"


CTX = Context(competitor_names=("Acme Data",), subject_name="Acme Data", positioning=None)


def _unit(**kw) -> UnitIn:
    base = dict(
        unit_id="u#v0", record_id="u", variant_id="u#v0", platform="google", sub_platform=None, format="search",
        brand="Globex Leads", is_subject_brand=False, is_lead_form=False, body=None, headline=None,
        description=None, cta_text=None, display_url=None, destination_url=None, primary_text_cutoff=None, assets=(),
    )
    base.update(kw)
    return UnitIn(**base)


def _payload(unit: UnitIn, element: str) -> dict:
    return next(e for e in extract_unit(unit, CTX) if e.element == element).payload


def test_search_headlines_list_keeps_a_pipe_inside_a_headline():
    u = _unit(headlines=("Leads | Fast", "Free Trial", "No Limits"))
    assert _payload(u, "hook")["headline"] == "Leads | Fast"
    assert _payload(u, "offer")["headlines"] == ["Free Trial", "No Limits"]


def test_search_falls_back_to_the_joined_headline():
    u = _unit(headline="Leads | Free Trial")
    assert _payload(u, "hook")["headline"] == "Leads"


def test_message_hook_is_sender_plus_opening_line():
    u = _unit(platform="linkedin", format="message", body="Hi there.\nWant a demo?", sender="Pat Example")
    hook = _payload(u, "hook")
    assert hook["sender"] == "Pat Example" and hook["opening_line"] == "Hi there."
