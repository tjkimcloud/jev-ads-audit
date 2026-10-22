"""The competitor dashboard: one self-contained, offline HTML file built from the workspace DB.

Built on a copy of the fictional Acme example after normalize + elements + a mocked judge (the
FakeJev of test_pipeline_acme). Ad text is untrusted: hostile copy must stay inert data.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path

import pytest

from adsaudit.dashboard import build as dash
from tests.media_fakes import image_bytes
from tests.test_pipeline_acme import ALL, ACME, FakeJev, _isolated, run  # noqa: F401 (autouse fixture)

HOSTILE_BODY = 'Hi </script><img src=x onerror="alert(1)">  line  ‮desrever‬ <!-- & "q"'
HOSTILE_HOOK = "</SCRIPT ><svg onload=alert(2)> hook ⁦iso⁩"
HOSTILE_BRAND = "Evil <b>Brand</b> ‮"
JS_LINK = "javascript:alert(document.domain)"


@pytest.fixture
def jev(monkeypatch):
    fake = FakeJev()
    monkeypatch.setattr("adsaudit.judge.client.requests.post", fake)
    return fake


@pytest.fixture
def ws(tmp_path):
    import shutil

    dest = tmp_path / "acme"
    shutil.copytree(ACME, dest)
    return dest


@pytest.fixture
def judged(ws, jev, capsys):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", ALL)
    assert code == 0, err
    return ws


def _db(ws: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(ws / "audit.db")
    conn.row_factory = sqlite3.Row
    return conn


def _build(capsys, ws: Path, *extra: str) -> Path:
    code, out, err = run(capsys, "-w", str(ws), "dashboard", *extra)
    assert code == 0, err
    path = Path(out.strip().splitlines()[-1])
    assert path.is_file()
    return path


class _Collector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags: list[tuple[str, dict]] = []
        self.blocks: dict[str, list[str]] = {"script": [], "style": []}
        self._in: str | None = None
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag in self.blocks:
            self._in, self._buf = tag, []

    def handle_endtag(self, tag):
        if tag == self._in:
            self.blocks[tag].append("".join(self._buf))
            self._in = None

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def _parse(html: str) -> _Collector:
    c = _Collector()
    c.feed(html)
    c.close()
    return c


def _data(html: str) -> dict:
    m = re.search(r'<script type="application/json" id="data">(.*?)</script>', html, re.S)
    assert m, "no embedded data block"
    return json.loads(m.group(1))


def _sha(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"


# --- building ------------------------------------------------------------------------------------


def test_builds_into_reports_with_all_sections_and_db_counts(capsys, judged):
    path = _build(capsys, judged)
    assert path.parent == judged / "reports"
    assert re.fullmatch(r"dashboard-\d{8}T\d{6}Z(-\d+)?\.html", path.name)
    html = path.read_text(encoding="utf-8")
    for section in ("overview", "profiles", "market", "gallery", "searches", "method"):
        assert f'id="{section}"' in html
    data = _data(html)
    with closing(_db(judged)) as conn:
        ads = conn.execute("SELECT COUNT(DISTINCT record_id) FROM current_variants").fetchone()[0]
        units = conn.execute("SELECT COUNT(*) FROM current_variants").fetchone()[0]
        brands = {r[0] for r in conn.execute("SELECT DISTINCT a.brand FROM current_variants v JOIN ads a USING (record_id)")}
        platforms = {r[0] for r in conn.execute("SELECT DISTINCT platform FROM ads")}
        judgments = conn.execute("SELECT COUNT(*) FROM judgments").fetchone()[0]
    counts = data["meta"]["counts"]
    assert counts["ads"] == ads and counts["units"] == units == len(data["units"])
    assert counts["brands"] == len(brands) and {b["name"] for b in data["brands"]} >= brands
    assert set(counts["channels"]) == platforms
    assert 0 < counts["concepts"] <= units
    assert data["meta"]["judgments_total"] == judgments  # one fresh judge run: all current
    assert data["meta"]["judgments_reviewed"] == 0
    with closing(_db(judged)) as conn:
        lo, hi = conn.execute("SELECT MIN(first_seen), MAX(last_seen) FROM ads").fetchone()
    assert data["meta"]["date_range"] == [lo, hi]
    assert data["meta"]["small_sample"]  # every Acme brand has fewer than 30 ads
    assert [b["name"] for b in data["brands"] if b["is_subject"]] == ["Acme Data"]
    assert data["meta"]["packs"] and data["meta"]["packs"][0]["model"]


def _add_visual(conn, unit_id: str, answers: dict[str, float]) -> list[int]:
    """A visual element for the unit plus noul judgments on it (Acme has no images to judge)."""
    payload = json.dumps({"image": "img-" + "0" * 64})
    digest = hashlib.sha256(payload.encode()).hexdigest()
    conn.execute(
        "INSERT INTO elements (unit_id, element, record_id, variant_id, payload, extraction_method, payload_sha256) "
        "VALUES (?, 'visual', ?, ?, ?, 'code', ?) ON CONFLICT (unit_id, element) DO UPDATE SET "
        "payload = excluded.payload, payload_sha256 = excluded.payload_sha256, skipped_reason = NULL", (unit_id, unit_id.split("#")[0], unit_id, payload, digest))
    ids = []
    for qid, p in answers.items():
        cur = conn.execute(
            "INSERT INTO judgments (unit_id, element, question_id, pack, pack_version, model, answer, state_sha256, at) "
            "VALUES (?, 'visual', ?, 'core', 'core@3#test', 'jev-test', ?, ?, '2026-10-05T00:00:00Z')",
            (unit_id, qid, json.dumps({"type": "noul", "noul": p}), digest))
        ids.append(cur.lastrowid)
    return ids


def _units_of(conn, brand: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT v.variant_id FROM current_variants v JOIN ads a USING (record_id) WHERE a.brand = ? "
        "ORDER BY v.variant_id", (brand,))]


def test_profiles_have_distributions_rates_and_examples(capsys, judged):
    with closing(_db(judged)) as conn, conn:
        units = _units_of(conn, "Globex Leads")
        _add_visual(conn, units[0], {"shows_product": 0.9, "has_human_face": 0.2})
        _add_visual(conn, units[1], {"shows_product": 0.3})
    data = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    globex = next(b for b in data["brands"] if b["name"] == "Globex Leads")
    hook = globex["dist"]["hook_type"]
    assert hook["n"] > 0 and sum(c for _, c in hook["counts"]) == hook["n"]
    assert hook["counts"][0][0] == "pain"  # FakeJev picks the first option
    rate = globex["rates"]["shows_product"]
    assert rate == {"n": 2, "yes": 1}
    assert globex["rates"]["has_human_face"] == {"n": 1, "yes": 0}
    assert globex["rates"]["text_heavy"] == {"n": 0, "yes": 0}
    visual = {v["brand"]: v for v in data["market"]["visual"]}
    assert visual["Globex Leads"]["product"] == {"n": 2, "yes": 1}
    assert globex["present"]["pain"]["n"] > 0
    assert 1 <= len(globex["examples"]) <= 5
    ids = {u["id"] for u in data["units"]}
    assert set(globex["examples"]) <= ids
    assert "hook_type" in data["questions"] and data["questions"]["hook_type"]["options"]


def test_market_map_counts_and_open_crowded(capsys, judged):
    data = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    pain = data["market"]["pain"]
    assert "other" not in pain["options"] and "unclear" not in pain["options"]
    rows = {r["brand"]: r for r in pain["rows"]}
    globex = rows["Globex Leads"]
    # FakeJev: every per-option noul is 0.7, so every judged ad expresses every pain.
    assert all(globex["cells"][o] == globex["n"] for o in pain["options"])
    assert pain["open"] == [] and set(pain["crowded"]) == set(pain["options"])
    assert data["market"]["visual"]


def test_market_map_pure_logic():
    units = [
        {"brand": "B1", "subject": False, "labels": {"primary_pain": "a", "pains_present.b": 0.9, "pains_present.c": 0.2}},
        {"brand": "B1", "subject": False, "labels": {"primary_pain": "a"}},
        {"brand": "B2", "subject": False, "labels": {"primary_pain": "a"}},
        *({"brand": "B2", "subject": False, "labels": {"primary_pain": "d" if i == 0 else "a"}} for i in range(9)),
        {"brand": "B3", "subject": False, "labels": {}},
        {"brand": "Me", "subject": True, "labels": {"primary_pain": "c"}},
    ]
    m = dash.angle_matrix(units, "pain", ["a", "b", "c", "d"])
    rows = {r["brand"]: r for r in m["rows"]}
    assert rows["B1"]["n"] == 2 and rows["B1"]["cells"] == {"a": 2, "b": 1, "c": 0, "d": 0}
    assert rows["B3"]["n"] == 0
    assert rows["Me"]["cells"]["c"] == 1
    assert rows["B2"]["n"] == 10 and rows["B2"]["cells"]["d"] == 1
    # c is used only by the subject brand: still open among competitors. a: both judged competitors
    # use it heavily. b: only B1. d: B2 uses it in 1 of 10 ads, below the crowded share.
    assert m["open"] == ["c"]
    assert m["crowded"] == ["a"]


def test_hostile_ad_text_is_inert(capsys, judged):
    with closing(_db(judged)) as conn, conn:
        unit = conn.execute(
            "SELECT v.variant_id, v.record_id FROM current_variants v JOIN ads a USING (record_id) "
            "WHERE a.brand = 'Globex Leads' ORDER BY v.variant_id LIMIT 1"
        ).fetchone()
        conn.execute("UPDATE variants SET body = ?, headline = ?, cta_text = ? WHERE variant_id = ?",
                     (HOSTILE_BODY, HOSTILE_HOOK, '"><script>x</script>', unit["variant_id"]))
        conn.execute("UPDATE ads SET library_url = ?, brand = ? WHERE record_id = ?",
                     (JS_LINK, HOSTILE_BRAND, unit["record_id"]))
        conn.execute("UPDATE elements SET payload = ? WHERE unit_id = ? AND element = 'hook'",
                     (json.dumps({"text": HOSTILE_HOOK}), unit["variant_id"]))
        sid = "s-1"
        conn.execute("INSERT INTO searches VALUES (?, (SELECT run_id FROM runs LIMIT 1), ?, '{}', "
                     "'2026-10-05T00:00:00+00:00', 3, 1, 0)", (sid, HOSTILE_BODY))
        conn.execute("INSERT INTO search_results VALUES (?, ?, 0.9, 'central', 1, 1)", (sid, unit["variant_id"]))
    html = _build(capsys, judged).read_text(encoding="utf-8")

    # Raw text never appears unescaped.
    for needle in ("</script><img", "<img", "<svg", " ", " ", "‮", "⁦", "<b>", "<!--"):
        assert needle not in html, needle
    p = _parse(html)
    tags = [t for t, _ in p.tags]
    assert tags.count("script") == 2 and "img" not in tags and "svg" not in tags
    assert all(not k.startswith("on") for _, attrs in p.tags for k in attrs)
    assert [a.get("type") for t, a in p.tags if t == "script"] == ["application/json", None]

    data = _data(html)
    u = next(x for x in data["units"] if x["id"] == unit["variant_id"])
    assert u["body"] == HOSTILE_BODY and u["headline"] == HOSTILE_HOOK and u["hook"].startswith("</SCRIPT >")
    assert u["brand"] == HOSTILE_BRAND
    assert u["link"] is None  # javascript: rejected in Python
    assert HOSTILE_BRAND in {b["name"] for b in data["brands"]}
    assert data["searches"][0]["query"] == HOSTILE_BODY
    assert data["searches"][0]["by_brand"] == [[HOSTILE_BRAND, 1]]


def test_csp_present_and_hashes_match_inline_blocks(capsys, judged):
    html = _build(capsys, judged).read_text(encoding="utf-8")
    p = _parse(html)
    metas = [a for t, a in p.tags if t == "meta" and a.get("http-equiv", "").lower() == "content-security-policy"]
    assert len(metas) == 1
    csp = metas[0]["content"]
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";") if d.strip())
    assert directives["default-src"] == "'none'"
    assert directives["img-src"] == "data:"
    assert len(p.blocks["style"]) == 1 and directives["style-src"] == _sha(p.blocks["style"][0])
    code = [s for s, (_, a) in zip(p.blocks["script"], [x for x in p.tags if x[0] == "script"]) if not a.get("type")]
    assert len(code) == 1 and directives["script-src"] == _sha(code[0])
    # No remote references anywhere.
    assert not re.search(r"""(src|href)\s*=\s*["']?(https?:)?//""", html)


def test_review_corrections_override_and_are_marked(capsys, judged):
    with closing(_db(judged)) as conn, conn:
        rows = conn.execute(
            "SELECT j.judgment_id, j.unit_id, j.question_id FROM judgments j JOIN elements e "
            "ON e.unit_id = j.unit_id AND e.element = j.element AND e.payload_sha256 = j.state_sha256 "
            "WHERE j.question_id = 'hook_type' ORDER BY j.judgment_id"
        ).fetchall()
        hook = rows[0]
        product_unit = _units_of(conn, "Globex Leads")[0]
        product_id = _add_visual(conn, product_unit, {"shows_product": 0.9})[0]
        add = "INSERT INTO reviews (judgment_id, reviewer, decision, corrected_answer, at) VALUES (?, 'Pat', ?, ?, ?)"
        conn.execute(add, (hook["judgment_id"], "correct", json.dumps({"choice": "stat_led"}), "2026-10-05T00:00:00Z"))
        conn.execute(add, (hook["judgment_id"], "correct", json.dumps({"choice": "question"}), "2026-10-06T00:00:00Z"))
        conn.execute(add, (hook["judgment_id"], "skip", None, "2026-10-07T00:00:00Z"))
        conn.execute(add, (product_id, "correct", json.dumps({"noul": False}), "2026-10-06T00:00:00Z"))
        confirm = next(r for r in rows if r["question_id"] == "hook_type" and r["unit_id"] != hook["unit_id"])
        conn.execute(add, (confirm["judgment_id"], "confirm", None, "2026-10-06T00:00:00Z"))
    data = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    units = {u["id"]: u for u in data["units"]}
    assert units[hook["unit_id"]]["labels"]["hook_type"] == "question"
    assert "hook_type" in units[hook["unit_id"]]["reviewed"]
    assert units[product_unit]["labels"]["shows_product"] == 0.0
    assert units[confirm["unit_id"]]["labels"]["hook_type"] == "pain"
    assert "hook_type" in units[confirm["unit_id"]]["reviewed"]
    assert data["meta"]["judgments_reviewed"] == 3


def _add_thumbs(ws: Path, n: int, *, escape: bool = False) -> list[str]:
    thumbs = ws / "media" / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)
    shas = []
    with closing(_db(ws)) as conn, conn:
        assets = conn.execute(
            "SELECT asset_id FROM current_assets WHERE kind != 'logo' ORDER BY record_id, asset_id LIMIT ?", (n,)
        ).fetchall()
        assert len(assets) == n
        for i, a in enumerate(assets):
            data = image_bytes((40, 30), fmt="JPEG", color=(10 * i, 20, 30))
            sha = hashlib.sha256(data).hexdigest()
            (thumbs / f"{sha}.jpg").write_bytes(data)
            rel = f"media/thumbs/{sha}.jpg"
            if escape:
                outside = ws / f"{sha}.jpg"
                outside.write_bytes(data)
                rel = f"media/thumbs/../{sha}.jpg"
            conn.execute("UPDATE assets SET thumb_path = ?, sha256 = ? WHERE asset_id = ?", (rel, sha, a["asset_id"]))
            shas.append(sha)
    return shas


def test_thumbnails_embedded_up_to_max_images(capsys, judged):
    shas = _add_thumbs(judged, 3)
    data = _data(_build(capsys, judged, "--max-images", "2").read_text(encoding="utf-8"))
    assert len(data["images"]) == 2
    assert all(v.startswith("data:image/jpeg;base64,") for v in data["images"].values())
    with_img = [u for u in data["units"] if u["img"]]
    assert {u["img"] for u in with_img} == set(shas)
    assert sum(1 for u in with_img if u["img"] not in data["images"]) == 1  # shown as "image not embedded"
    assert data["meta"]["images_embedded"] == 2 and data["meta"]["images_total"] == 3


def test_thumbnail_outside_media_thumbs_is_not_embedded(capsys, judged):
    _add_thumbs(judged, 1, escape=True)
    data = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    assert data["images"] == {}


def test_out_option_and_zero_judgments(capsys, ws, tmp_path):
    code, _, err = run(capsys, "-w", str(ws), "run", "--stages", "normalize,elements")
    assert code == 0, err
    out = tmp_path / "x" / "dash.html"
    path = _build(capsys, ws, "--out", str(out))
    assert path == out
    data = _data(path.read_text(encoding="utf-8"))
    assert data["meta"]["counts"]["ads"] > 0
    assert data["meta"]["judgments_total"] == 0
    assert all(b["judged"] == 0 for b in data["brands"])
    assert data["market"]["pain"]["open"] == [] and data["market"]["pain"]["crowded"] == []


def test_empty_workspace_builds(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    code, _, err = run(capsys, "init", "empty")
    assert code == 0, err
    path = _build(capsys, tmp_path / "workspaces" / "empty")
    data = _data(path.read_text(encoding="utf-8"))
    assert data["meta"]["counts"]["ads"] == 0 and data["units"] == [] and data["searches"] == []
    assert data["meta"]["date_range"] is None


def test_one_brand(capsys, judged):
    with closing(_db(judged)) as conn, conn:
        conn.execute("UPDATE ads SET brand = 'Globex Leads', is_subject_brand = 0")
    data = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    assert [b["name"] for b in data["brands"] if b["ads"]] == ["Globex Leads"]


def test_bad_max_images_is_a_usage_error(capsys, judged):
    with pytest.raises(SystemExit):
        run(capsys, "-w", str(judged), "dashboard", "--max-images", "-1")


# --- static checks on the page code --------------------------------------------------------------


def _static(name: str) -> str:
    return resources.files("adsaudit.dashboard").joinpath("static", name).read_text(encoding="utf-8")


def test_page_script_uses_dom_apis_only():
    js = _static("dashboard.js")
    for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function",
                   "setAttribute(\"on", "setAttribute('on", "srcdoc", "javascript:", "setTimeout(\"", "fetch("):
        assert banned not in js, banned
    assert "textContent" in js


def test_static_blocks_cannot_close_their_tags():
    assert "</script" not in _static("dashboard.js").lower()
    assert "</style" not in _static("dashboard.css").lower()


# --- concepts and Thought Leader ads ---------------------------------------------------------------


def _same_creative(conn, units: list[str]) -> None:
    conn.executemany(
        "UPDATE variants SET headline = 'One fictional idea', body = 'The same fictional creative, promoted again.', "
        "cta_text = 'Learn more' WHERE variant_id = ?", [(u,) for u in units])


def twin_units_of(data: dict, ids: list[str]) -> list[dict]:
    return [u for u in data["units"] if u["id"] in ids]


def _brand(data: dict, name: str) -> dict:
    return next(b for b in data["brands"] if b["name"] == name)


def test_concept_counting_is_the_default_and_variants_is_a_toggle(capsys, judged):
    with closing(_db(judged)) as conn, conn:
        twins = [r[0] for r in conn.execute(
            "SELECT v.variant_id FROM current_variants v JOIN ads a USING (record_id) "
            "WHERE a.brand = 'Globex Leads' AND a.platform = 'linkedin' ORDER BY v.variant_id LIMIT 2")]
        assert len(twins) == 2
        _same_creative(conn, twins)
        sid = "s-concepts"
        conn.execute("INSERT INTO searches VALUES (?, (SELECT run_id FROM runs LIMIT 1), 'fictional idea', '{}', "
                     "'2026-10-05T00:00:00+00:00', 2, 2, 0)", (sid,))
        conn.executemany("INSERT INTO search_results VALUES (?, ?, 0.9, 'central', ?, 1)",
                         [(sid, u, i) for i, u in enumerate(twins, 1)])
    code, out, err = run(capsys, "-w", str(judged), "concepts")
    assert code == 0, err
    with closing(_db(judged)) as conn:
        assert conn.execute("SELECT COUNT(DISTINCT concept_id) FROM variant_concepts WHERE variant_id IN (?, ?)",
                            twins).fetchone()[0] == 1
        globex_variants, globex_concepts = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT vc.concept_id) FROM current_variants v JOIN ads a USING (record_id) "
            "JOIN variant_concepts vc ON vc.variant_id = v.variant_id WHERE a.brand = 'Globex Leads'").fetchone()
        all_concepts = conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0]
    assert globex_concepts < globex_variants

    by_concept = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    by_variant = _data(_build(capsys, judged, "--count", "variants").read_text(encoding="utf-8"))
    assert by_concept["meta"]["count_mode"] == "concepts" and by_concept["meta"]["unit_label"] == "concepts"
    assert by_variant["meta"]["count_mode"] == "variants" and by_variant["meta"]["unit_label"] == "ads"
    assert by_concept["meta"]["counts"]["concepts"] == all_concepts
    assert by_concept["meta"]["concepts_missing"] == 0

    gc, gv = _brand(by_concept, "Globex Leads"), _brand(by_variant, "Globex Leads")
    hooked = [u for u in by_concept["units"] if u["brand"] == "Globex Leads" and "hook_type" in u["labels"]]
    assert gv["dist"]["hook_type"]["n"] == len(hooked)
    assert gc["dist"]["hook_type"]["n"] == len({u["concept"] for u in hooked}) == len(hooked) - 1
    assert gc["counted"] == globex_concepts and gv["counted"] == globex_variants
    assert gc["units"] == gv["units"] == globex_variants  # the gallery still has every variant
    assert len(by_concept["units"]) == len(by_variant["units"])
    rows_c = {r["brand"]: r for r in by_concept["market"]["pain"]["rows"]}
    rows_v = {r["brand"]: r for r in by_variant["market"]["pain"]["rows"]}
    pained = [u for u in by_variant["units"] if u["brand"] == "Globex Leads" and "primary_pain" in u["labels"]]
    assert all(u in pained for u in twin_units_of(by_variant, twins))
    assert rows_v["Globex Leads"]["n"] == len(pained)
    assert rows_c["Globex Leads"]["n"] == len({u["concept"] for u in pained}) == len(pained) - 1
    vis_c = {v["brand"]: v for v in by_concept["market"]["visual"]}
    assert vis_c["Globex Leads"]["product"]["n"] <= globex_concepts

    search_c = next(s for s in by_concept["searches"] if s["query"] == "fictional idea")
    search_v = next(s for s in by_variant["searches"] if s["query"] == "fictional idea")
    assert search_c["by_brand"] == [["Globex Leads", 1]] and search_v["by_brand"] == [["Globex Leads", 2]]

    twin_units = [u for u in by_concept["units"] if u["id"] in twins]
    assert len({u["concept"] for u in twin_units}) == 1
    assert {u["concept_size"] for u in twin_units} == {2}


def test_without_a_concepts_run_every_variant_is_its_own_concept(capsys, judged):
    data = _data(_build(capsys, judged).read_text(encoding="utf-8"))
    assert data["meta"]["count_mode"] == "concepts"
    assert data["meta"]["concepts_missing"] == data["meta"]["counts"]["units"]
    assert data["meta"]["counts"]["concepts"] == data["meta"]["counts"]["units"]


def test_bad_count_mode_is_a_usage_error(capsys, judged):
    with pytest.raises(SystemExit):
        run(capsys, "-w", str(judged), "dashboard", "--count", "brands")


def test_thought_leader_share_and_badge(capsys, judged):
    with closing(_db(judged)) as conn, conn:
        record = conn.execute(
            "SELECT a.record_id FROM ads a JOIN current_variants v USING (record_id) WHERE a.brand = 'Globex Leads' "
            "ORDER BY a.record_id LIMIT 1").fetchone()[0]
        conn.execute("UPDATE ads SET is_thought_leader = 1 WHERE record_id = ?", (record,))
        conn.execute("UPDATE ads SET is_thought_leader = 0 WHERE record_id != ?", (record,))
        n_variants = conn.execute("SELECT COUNT(*) FROM current_variants WHERE record_id = ?", (record,)).fetchone()[0]
    data = _data(_build(capsys, judged, "--count", "variants").read_text(encoding="utf-8"))
    globex = _brand(data, "Globex Leads")
    assert globex["tl"] == {"n": globex["counted"], "yes": n_variants}
    assert all(b["tl"]["yes"] == 0 for b in data["brands"] if b["name"] != "Globex Leads")
    assert {u["id"] for u in data["units"] if u["tl"]} == {u["id"] for u in data["units"] if u["record"] == record}
    js = _static("dashboard.js")
    assert "Thought Leader" in js and "u.tl" in js and "unit_label" in js
