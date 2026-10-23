"""Written briefs: `brief-data` (the only numbers a brief may use) and `check-brief` (the guard).

brief-data runs on a copy of the fictional Acme example after normalize + elements + a mocked
judge. check-brief runs on a small hand-made data document so each planted error is exact.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from adsaudit.brief import check as check_mod
from adsaudit.brief.data import directional_below_n
from tests.test_pipeline_acme import ALL, ACME, FakeJev, _isolated, run  # noqa: F401 (autouse fixture)

REPO = Path(__file__).resolve().parent.parent
SKILL = REPO / ".claude" / "skills" / "adsaudit-brief" / "SKILL.md"


@pytest.fixture
def jev(monkeypatch):
    fake = FakeJev()
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)
    return fake


@pytest.fixture
def judged(tmp_path, jev, capsys):
    import shutil

    dest = tmp_path / "acme"
    shutil.copytree(ACME, dest)
    code, _, err = run(capsys, "-w", str(dest), "run", "--stages", ALL)
    assert code == 0, err
    return dest


def _brief_data(capsys, ws: Path, *extra: str) -> dict:
    code, out, err = run(capsys, "-w", str(ws), "brief-data", *extra)
    assert code == 0, err
    return json.loads(out)


def _facts(data: dict) -> dict[str, dict]:
    found: dict[str, dict] = {}

    def walk(node):
        if isinstance(node, dict):
            if "fact_id" in node:
                found[node["fact_id"]] = node
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    return found


# --- brief-data ----------------------------------------------------------------------------------


def test_brief_data_shape(capsys, judged):
    data = _brief_data(capsys, judged)
    assert data["schema"] == "adsaudit.brief-data/1"
    assert data["workspace"] == "acme-demo"
    assert data["count_mode"] == "concepts"
    assert set(data["data_window"]) == {"first_seen", "last_seen"}
    assert data["sample_flags"]["directional_below_n"] == 5
    assert data["subject"]["name"] == "Acme Data"
    assert "credit limits" in data["subject"]["positioning"]
    assert "untrusted" in data["untrusted_notice"].lower()
    review = data["review"]
    assert review["fact_id"] == "review.reviewed" and review["count"] == 0 and review["n"] > 0

    names = [b["name"] for b in data["brands"]]
    assert names[0] == "Acme Data" and {"Globex Leads", "Initech Intel"} <= set(names)
    globex = next(b for b in data["brands"] if b["name"] == "Globex Leads")
    assert globex["slug"] == "globex-leads" and globex["is_subject"] is False
    totals = {f["fact_id"]: f for f in globex["totals"]}
    assert totals["globex-leads.ads"]["count"] > 0
    assert totals["globex-leads.concepts"]["count"] > 0
    # every distribution lists every pack option (zeros included), with value, count, n, share, pct
    offer = globex["distributions"]["offer_type"]
    assert len(offer) > 2
    for f in offer:
        assert set(f) >= {"fact_id", "value", "count", "n", "share", "pct", "directional"}
        assert f["fact_id"] == f"globex-leads.offer_type.{f['value']}"
        assert abs(f["pct"] - f["share"] * 100) <= 0.5
        assert f["directional"] == (f["n"] < 5)
    assert sum(f["count"] for f in offer) == offer[0]["n"]
    for key in ("visual_rates", "pains_present", "promises_present"):
        assert globex[key], key
        assert all(f["fact_id"].startswith("globex-leads.") for f in globex[key])
    assert {f["fact_id"] for f in globex["visual_rates"]} >= {
        "globex-leads.shows_product.yes", "globex-leads.has_human_face.yes", "globex-leads.visual_carries_hook.yes"}
    assert globex["thought_leader"]["fact_id"] == "globex-leads.thought_leader.yes"

    ex = globex["examples"]
    assert ex and len(ex) <= 8
    for e in ex:
        assert set(e) >= {"record_id", "library_url", "hook", "labels", "has_image"}
        assert set(e["hook"]) == {"untrusted_text"} and len(e["hook"]["untrusted_text"]) <= 200

    for kind in ("promise", "pain"):
        m = data["market"][kind]
        assert set(m) >= {"open", "crowded", "facts"}
        for opt in m["open"] + m["crowded"]:
            assert f"market.{kind}.{opt}" in {f["fact_id"] for f in m["facts"]}


def test_fact_ids_are_unique_and_stable(capsys, judged):
    first = _brief_data(capsys, judged)
    second = _brief_data(capsys, judged)
    ids = list(_facts(first))
    assert len(ids) == len(set(ids)) > 50
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", i) for i in ids)
    strip = lambda d: {k: v for k, v in d.items() if k != "generated_at"}  # noqa: E731
    assert strip(first) == strip(second)


def test_brief_data_brand_filter_and_out_file(capsys, judged, tmp_path):
    out = tmp_path / "data.json"
    code, stdout, err = run(capsys, "-w", str(judged), "brief-data", "--brand", "globex leads", "--out", str(out))
    assert code == 0, err
    assert str(out) in stdout
    data = json.loads(out.read_text(encoding="utf-8"))
    assert [b["name"] for b in data["brands"]] == ["Globex Leads"]
    assert data["market"]["promise"]["facts"]  # the market stays whole


def test_brief_data_unknown_brand_is_a_user_error(capsys, judged):
    code, _, err = run(capsys, "-w", str(judged), "brief-data", "--brand", "Nobody Inc")
    assert code == 2 and "Nobody Inc" in err


def test_brief_data_variants_mode(capsys, judged):
    data = _brief_data(capsys, judged, "--count", "variants")
    assert data["count_mode"] == "variants" and data["unit_label"] == "ads"


def test_generated_data_accepts_a_brief_that_quotes_it(capsys, judged, tmp_path):
    data = _brief_data(capsys, judged)
    globex = next(b for b in data["brands"] if b["name"] == "Globex Leads")
    f = max(globex["distributions"]["offer_type"], key=lambda x: x["count"])
    ad = globex["examples"][0]["record_id"]
    word = " (directional)" if f["directional"] else ""
    brief = tmp_path / "brief.md"
    brief.write_text(
        f"# Globex Leads\n\n{f['pct']}% of concepts ({f['count']} of {f['n']}){word} use this offer "
        f"[{f['fact_id']}], for example [{ad}].\n", encoding="utf-8")
    path = tmp_path / "data.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    code, out, err = run(capsys, "check-brief", str(brief), "--data", str(path))
    assert code == 0, out + err


def test_directional_threshold():
    assert directional_below_n() == 5


# --- check-brief ---------------------------------------------------------------------------------

DATA = {
    "schema": "adsaudit.brief-data/1",
    "brands": [
        {
            "name": "Globex Leads", "slug": "globex-leads",
            "totals": [{"fact_id": "globex-leads.ads", "count": 12}],
            "distributions": {"offer_type": [
                {"fact_id": "globex-leads.offer_type.demo", "value": "demo", "count": 3, "n": 10,
                 "share": 0.3, "pct": 30, "directional": False},
                {"fact_id": "globex-leads.offer_type.free_trial", "value": "free_trial", "count": 1, "n": 10,
                 "share": 0.1, "pct": 10, "directional": False},
            ]},
            "examples": [{"record_id": "linkedin:111", "library_url": "https://example.com/ad/111",
                          "hook": {"untrusted_text": "Save 50% on contact data"}, "labels": {}, "has_image": True}],
        },
        {
            "name": "Initech Intel", "slug": "initech-intel",
            "distributions": {"hook_type": [
                {"fact_id": "initech-intel.hook_type.question", "value": "question", "count": 2, "n": 4,
                 "share": 0.5, "pct": 50, "directional": True},
            ]},
            "examples": [],
        },
    ],
}

GOOD = """# Globex Leads brief

## What they say

Globex leans on demos: 30% of its concepts (3 of 10) ask for one [globex-leads.offer_type.demo].
It ran 12 ads in the window [globex-leads.ads]. One hook reads "Save 50% on contact data" [linkedin:111].

- Free trials are rare, 1 of 10 concepts, n=10 [globex-leads.offer_type.free_trial]
- Initech opens with a question in 2 of 4 concepts, directional only [initech-intel.hook_type.question]

1. Test a no-demo offer (hypothesis) [globex-leads.offer_type.demo]

Data window 2026-01-01 to 2026-03-31; see https://example.com/ad/111 for the ad.
"""


def _check(tmp_path: Path, capsys, text: str) -> tuple[int, str]:
    data = tmp_path / "data.json"
    data.write_text(json.dumps(DATA), encoding="utf-8")
    brief = tmp_path / "brief.md"
    brief.write_text(text, encoding="utf-8")
    code, out, err = run(capsys, "check-brief", str(brief), "--data", str(data))
    return code, out + err


def test_check_brief_passes_a_correct_brief(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD)
    assert code == 0, out
    assert "0 violations" in out


def test_check_brief_catches_a_wrong_percentage(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD.replace("30% of its", "35% of its"))
    assert code == 4
    assert re.search(r"line 5: .*35%", out)


def test_check_brief_catches_a_fabricated_ad_id(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD.replace("[linkedin:111]", "[linkedin:999]"))
    assert code == 4
    assert re.search(r"line 6: .*linkedin:999", out)


def test_check_brief_catches_a_count_off_by_one(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD.replace("(3 of 10)", "(4 of 10)"))
    assert code == 4 and re.search(r"line 5: .*4 of 10", out)
    code, out = _check(tmp_path, capsys, GOOD.replace("It ran 12 ads", "It ran 13 ads"))
    assert code == 4 and re.search(r"line 6: .*13", out)


def test_check_brief_requires_directional_for_small_cells(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD.replace(", directional only", ""))
    assert code == 4
    assert re.search(r"line 9: .*directional", out)


def test_check_brief_numbers_must_match_the_cited_fact(tmp_path, capsys):
    # 10% is a real fact, but not the one this line cites
    code, out = _check(tmp_path, capsys, GOOD.replace("30% of its", "10% of its"))
    assert code == 4 and "line 5" in out


def test_check_brief_flags_uncited_numbers(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD + "\nRoughly 30% of the market does this.\n")
    assert code == 4 and re.search(r"line 15: .*cite", out)


def test_check_brief_flags_unknown_fact_ids(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD.replace("[globex-leads.ads]", "[globex-leads.ads_total]"))
    assert code == 4 and "globex-leads.ads_total" in out


def test_check_brief_quotes_with_numbers_must_come_from_example_hooks(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD.replace('"Save 50% on contact data"', '"Save 70% on contact data"'))
    assert code == 4 and "line 6" in out


def test_check_brief_ignores_code_blocks(tmp_path, capsys):
    code, out = _check(tmp_path, capsys, GOOD + "\n```\nadsaudit -w ws brief-data --out 99.json\n```\n")
    assert code == 0, out


def test_check_brief_bad_data_file_is_a_user_error(tmp_path, capsys):
    brief = tmp_path / "brief.md"
    brief.write_text(GOOD, encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text("not json", encoding="utf-8")
    code, _, err = run(capsys, "check-brief", str(brief), "--data", str(bad))
    assert code == 2 and "bad.json" in err


def test_check_brief_api_returns_violations():
    violations = check_mod.check_text("Half of them, 50% [nope.fact]\n", DATA)
    assert violations and all(v.line == 1 for v in violations)


# --- the shipped skill ---------------------------------------------------------------------------


def test_skill_has_valid_frontmatter():
    text = SKILL.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert m, "no frontmatter"
    meta = yaml.safe_load(m.group(1))
    assert meta["name"] == "adsaudit-brief"
    desc = meta["description"]
    for trigger in ("write competitor briefs", "strategy brief for", "what is"):
        assert trigger in desc
    body = text[m.end():]
    for step in ("brief-data", "check-brief", "untrusted", "fact_id", "hypothesis", "directional"):
        assert step in body, step


FICTIONAL = {"Acme", "Globex", "Initech"}


def test_skill_names_only_fictional_brands():
    text = SKILL.read_text(encoding="utf-8")
    # Brand names in examples: a capitalized word before a company-ish suffix, or in a fact_id / file slug.
    named = set(re.findall(r"\b([A-Z][a-z]+) (?:Leads|Intel|Data|Inc|Corp)\b", text))
    named |= {s.capitalize() for s in re.findall(r"\bbrief-([a-z]+)-", text) if s not in ("brand", "data")}
    named |= {s.capitalize() for s in re.findall(r"\[([a-z]+)-[a-z]+\.", text)}
    assert named and named <= FICTIONAL, named - FICTIONAL
    # And nothing on the private blocklist, when one is configured on this machine.
    from adsaudit.ops.guard import load_blocklist, normalize

    hay = normalize(text)
    hits = sum(1 for t in load_blocklist() if normalize(t) in hay)
    assert hits == 0, f"{hits} blocklisted term(s) in the skill"  # never print the terms
