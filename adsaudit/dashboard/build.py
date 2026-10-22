"""Competitor dashboard: one self-contained, offline HTML file built from the workspace database.

`adsaudit -w WS dashboard [--out PATH] [--max-images N]` writes <ws>/reports/dashboard-<UTC ts>.html.

What it reads:
  - Current ads only: the current_variants / current_assets views. One creative unit = one current
    variant (the same unit the elements and judgments use); "ads" counts distinct records.
  - Current judgments only (review.answers.judgments_sql: state_sha256 equals the element's
    payload_sha256, newest per question). Where a reviewer confirmed or corrected a judgment, the
    latest such review wins: a correction replaces Jev's answer, and both are marked reviewed.
  - Counting (--count): by default each concept (adsaudit.stages.concepts: the same creative
    repeated under several library records) counts once in the profiles, the market map and the
    saved-search brand counts, through its representative variant's current judgments.
    `--count variants` counts every current variant. A variant with no concept row (the concepts
    stage hasn't run since it appeared) is a concept of its own; meta.concepts_missing says how
    many. The gallery always shows every variant.
  - Thought Leader share: the share of a brand's counted units whose ad is a Thought Leader ad
    (ads.is_thought_leader).
  - Angles reuse the search report's rule (search.report.expressed): an ad expresses its primary
    pain/promise choice plus every option whose pains_present.* / promises_present.* noul is
    above 0.5.

Safety (ad text, brand names and search queries are untrusted, and the file gets shared):
  - All data goes into one <script type="application/json"> block. json.dumps(ensure_ascii=True)
    escapes every non-ASCII character (U+2028/2029 and bidi controls included), and <, > and &
    are then escaped as \\u003c etc., so nothing in the data can close the block or open a tag.
  - The page script renders with DOM APIs and textContent only (a test forbids innerHTML and
    friends). The static HTML holds no data at all.
  - CSP: default-src 'none'; img-src data:; style and script allowed only by the sha256 of the
    one inline <style> and the one inline <script>. No network requests are possible.
  - Links: safe_http_url (http/https, host, no credentials or control characters) here, and
    again in the page with new URL(); opened with rel="noopener noreferrer".
  - Thumbnails: data: URIs read only from files that resolve (symlinks followed) directly inside
    <ws>/media/thumbs/, at most --max-images distinct images (default 400), JPEG/PNG only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import Any

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import database
from adsaudit.packs import FALLBACK_OPTIONS, ResolvedPacks, load_packs
from adsaudit.paths import WorkspacePaths
from adsaudit.review.answers import judgments_sql
from adsaudit.review.server import safe_http_url
from adsaudit.search.report import ANGLE_KINDS, PRESENT_THRESHOLD, angle_options, expressed, hook_text
from adsaudit.stages.concepts import ConceptRef, concept_map

DEFAULT_MAX_IMAGES = 400
COUNT_MODES = ("concepts", "variants")
UNIT_LABELS = {"concepts": "concepts", "variants": "ads"}
SMALL_SAMPLE = 30  # fewer ads than this for any brand: "directional, not conclusive"
MAX_IMAGE_BYTES = 2 * 1024 * 1024
EXAMPLES_PER_BRAND = 4
TOP_SEARCH_MATCHES = 5
CHOICE_QUESTIONS = (
    "hook_type", "primary_pain", "main_promise", "offer_type", "proof_in_copy", "primary_persona",
    "awareness_stage", "tone", "emotional_driver", "visual_type",
)
RATE_QUESTIONS = ("shows_product", "has_human_face", "text_heavy", "logo_prominent", "visual_carries_hook")
CARD_LABELS = ("hook_type", "main_promise", "primary_pain", "offer_type", "visual_type")
# Visual openings for the "open angles" list: a competitor share below this is "rarely".
RARE_SHARE = 0.25
# A competitor counts toward "crowded" only if at least this share of its judged ads use the angle.
CROWDED_MIN_SHARE = 0.2
STATIC = "adsaudit.dashboard"
_SPACE = re.compile(r"\s+")
_IMAGE_TYPES = ((b"\xff\xd8\xff", "image/jpeg"), (b"\x89PNG\r\n\x1a\n", "image/png"))


# --- reading the database -----------------------------------------------------------------------


def _answer_value(answer: Any) -> str | float | None:
    """A stored Jev answer or a reviewer's correction -> choice key (str) or P(yes) (float)."""
    if not isinstance(answer, dict):
        return None
    if "choice" in answer:
        return answer["choice"] if isinstance(answer["choice"], str) else None
    if "noul" in answer:
        p = answer["noul"]
        if isinstance(p, bool):  # a correction: {"noul": true|false}
            return 1.0 if p else 0.0
        return float(p) if isinstance(p, (int, float)) else None
    return None  # scores are not shown


def _load(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def current_labels(conn: sqlite3.Connection) -> tuple[dict[str, dict], int, int]:
    """unit_id -> {"labels": {qid: value}, "reviewed": set(qid)}, plus (judgments, reviewed) counts."""
    sql = (
        "SELECT c.unit_id, c.question_id, c.answer, r.corrected_answer, r.decision FROM ("
        + judgments_sql(current_variants_only=True)
        + ") c LEFT JOIN reviews r ON r.review_id = (SELECT MAX(r2.review_id) FROM reviews r2 "
        "WHERE r2.judgment_id = c.judgment_id AND r2.decision IN ('confirm', 'correct'))"
    )
    out: dict[str, dict] = defaultdict(lambda: {"labels": {}, "reviewed": set()})
    total = reviewed = 0
    for r in conn.execute(sql):
        total += 1
        value = _answer_value(_load(r["answer"]))
        if r["decision"] is not None:
            reviewed += 1
            out[r["unit_id"]]["reviewed"].add(r["question_id"])
            if r["decision"] == "correct":
                value = _answer_value(_load(r["corrected_answer"]))
        if value is not None:
            out[r["unit_id"]]["labels"][r["question_id"]] = value
    return out, total, reviewed


def _thumbs(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """unit_id -> (sha256, thumb_path) of its first current non-logo asset with a thumbnail."""
    out: dict[str, tuple[str, str]] = {}
    for r in conn.execute(
        "SELECT variant_id, sha256, thumb_path FROM current_assets WHERE kind != 'logo' "
        "AND thumb_path IS NOT NULL AND sha256 IS NOT NULL ORDER BY variant_id, position, asset_id"
    ):
        if re.fullmatch(r"[0-9a-f]{64}", r["sha256"] or ""):
            out.setdefault(r["variant_id"], (r["sha256"], r["thumb_path"]))
    return out


def data_uri(ws_root: Path, thumb_path: str) -> str | None:
    """The thumbnail as a data: URI, or None unless it resolves to a JPEG/PNG file directly inside
    <ws>/media/thumbs/ and is at most MAX_IMAGE_BYTES."""
    thumbs = (ws_root / "media" / "thumbs").resolve()
    try:
        path = (ws_root / thumb_path).resolve(strict=True)
        if path.parent != thumbs or not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
            return None
        raw = path.read_bytes()
    except (OSError, RuntimeError, ValueError):
        return None
    mime = next((m for magic, m in _IMAGE_TYPES if raw.startswith(magic)), None)
    if mime is None:
        return None
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


def load_units(conn: sqlite3.Connection, labels: dict[str, dict],
               concepts: dict[str, ConceptRef] | None = None) -> list[dict]:
    concepts = concepts or {}
    hooks = {
        r["unit_id"]: hook_text(r["payload"])
        for r in conn.execute("SELECT unit_id, payload FROM elements WHERE element = 'hook' AND payload IS NOT NULL")
    }
    thumbs = _thumbs(conn)
    units = []
    for r in conn.execute(
        "SELECT v.variant_id, v.record_id, v.headline, v.body, v.description, v.cta_text, a.brand, "
        "a.is_subject_brand, a.platform, a.format, a.library_url, a.first_seen, a.last_seen, a.is_thought_leader "
        "FROM current_variants v JOIN ads a ON a.record_id = v.record_id "
        "ORDER BY a.is_subject_brand DESC, a.brand, a.record_id, v.version_index"
    ):
        uid = r["variant_id"]
        lab = labels.get(uid, {"labels": {}, "reviewed": set()})
        hook = hooks.get(uid) or next(
            (t.strip() for t in (r["headline"], r["body"]) if isinstance(t, str) and t.strip()), ""
        )
        ref = concepts.get(uid)
        units.append({
            "id": uid, "record": r["record_id"], "brand": r["brand"], "subject": bool(r["is_subject_brand"]),
            "platform": r["platform"], "format": r["format"], "headline": r["headline"], "body": r["body"],
            "description": r["description"], "cta": r["cta_text"], "hook": hook,
            "link": safe_http_url(r["library_url"]), "first_seen": r["first_seen"], "last_seen": r["last_seen"],
            "img": thumbs[uid][0] if uid in thumbs else None,
            "labels": dict(lab["labels"]), "reviewed": sorted(lab["reviewed"]),
            "tl": bool(r["is_thought_leader"]),
            "concept": ref.concept_id if ref else uid, "concept_size": ref.size if ref else 1,
            "rep": ref is None or ref.representative == uid,
            "_thumb_path": thumbs[uid][1] if uid in thumbs else None,
        })
    return units


# --- computing ----------------------------------------------------------------------------------


def _present(unit: dict, kind: str) -> dict[str, float]:
    prefix = ANGLE_KINDS[kind][1]
    return {q.removeprefix(prefix): v for q, v in unit["labels"].items()
            if q.startswith(prefix) and isinstance(v, float)}


def _expressed(unit: dict, kind: str) -> set[str] | None:
    """The options this unit expresses, or None when it has no judgment for this kind."""
    choice = unit["labels"].get(ANGLE_KINDS[kind][0])
    choice = choice if isinstance(choice, str) else None
    present = _present(unit, kind)
    if choice is None and not present:
        return None
    return expressed(choice, present)


def angle_matrix(units: list[dict], kind: str, options: list[str]) -> dict:
    """Brand x option counts of judged units expressing each option, with open and crowded options.

    open: no judged competitor ad expresses it. crowded: more than half of the competitors that
    have judged ads (and at least two of them) use it in at least CROWDED_MIN_SHARE of their
    judged ads. Both empty without judged
    competitor ads (unknown, not "everything is open").
    """
    rows: dict[str, dict] = {}
    for u in units:
        row = rows.setdefault(u["brand"], {"brand": u["brand"], "subject": u["subject"], "n": 0,
                                           "cells": dict.fromkeys(options, 0)})
        used = _expressed(u, kind)
        if used is None:
            continue
        row["n"] += 1
        for o in used:
            if o in row["cells"]:
                row["cells"][o] += 1
    competitors = [r for r in rows.values() if not r["subject"] and r["n"] > 0]
    open_ = [o for o in options if all(r["cells"][o] == 0 for r in competitors)] if competitors else []
    heavy = {o: sum(1 for r in competitors if r["cells"][o] >= CROWDED_MIN_SHARE * r["n"] and r["cells"][o])
             for o in options}
    crowded = [o for o in options if len(competitors) >= 2 and heavy[o] * 2 > len(competitors)]
    ordered = sorted(rows.values(), key=lambda r: (not r["subject"], r["brand"]))
    return {"options": options, "rows": ordered, "open": open_, "crowded": crowded}


def _rate(units: list[dict], qid: str) -> dict:
    values = [u["labels"][qid] for u in units if isinstance(u["labels"].get(qid), float)]
    return {"n": len(values), "yes": sum(1 for v in values if v >= 0.5)}


def _choice_options(resolved: ResolvedPacks | None, qid: str) -> tuple[list[str], dict[str, str]]:
    if resolved is None:
        return [], {}
    for questions in resolved.elements.values():
        q = questions.get(qid)
        if q is not None and isinstance(q.criteria, dict):
            return list(q.criteria), {k: str(v) for k, v in q.criteria.items()}
    return [], {}


def _title(qid: str) -> str:
    return qid.replace("_", " ").capitalize()


def _examples(units: list[dict], images: dict[str, str]) -> list[str]:
    ranked = sorted(units, key=lambda u: (u["img"] not in images, not u["labels"], u["record"]))
    out, seen = [], set()
    for u in ranked:
        if u["record"] in seen:
            continue
        seen.add(u["record"])
        out.append(u["id"])
        if len(out) == EXAMPLES_PER_BRAND:
            break
    return out


def counted_units(units: list[dict], count: str) -> list[dict]:
    """The units that count: every one, or one per concept (its representative)."""
    return list(units) if count == "variants" else [u for u in units if u["rep"]]


def _brand_profile(name: str, subject: bool, all_units: list[dict], images: dict[str, str], count: str) -> dict:
    units = counted_units(all_units, count)
    judged = [u for u in units if u["labels"]]
    dist = {}
    for qid in CHOICE_QUESTIONS:
        counts = Counter(u["labels"][qid] for u in units if isinstance(u["labels"].get(qid), str))
        dist[qid] = {"n": sum(counts.values()), "counts": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))}
    present = {}
    for kind in ANGLE_KINDS:
        counts: Counter = Counter()
        n = 0
        for u in units:
            p = _present(u, kind)
            if p:
                n += 1
                counts.update(o for o, v in p.items() if v > PRESENT_THRESHOLD)
        present[kind] = {"n": n, "counts": sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))}
    return {
        "name": name, "is_subject": subject, "ads": len({u["record"] for u in all_units}), "units": len(all_units),
        "concepts": len({u["concept"] for u in all_units}), "counted": len(units),
        "judged": len(judged), "dist": dist, "rates": {q: _rate(units, q) for q in RATE_QUESTIONS},
        "present": present, "examples": _examples(units, images),
        "tl": {"n": len(units), "yes": sum(1 for u in units if u["tl"])},
    }


def _open_angles(market: dict, visual: list[dict]) -> list[str]:
    lines = []
    for kind in ANGLE_KINDS:
        m = market[kind]
        if m["open"]:
            names = ", ".join(o.replace("_", " ") for o in m["open"])
            lines.append(f"No competitor ad uses these {kind}s: {names}")
    for key, what in (("product", "show the product"), ("faces", "show a human face")):
        rows = [v for v in visual if not v["subject"] and v[key]["n"] > 0]
        if rows and all(v[key]["yes"] / v[key]["n"] < RARE_SHARE for v in rows):
            shares = ", ".join(f"{v['brand']} {v[key]['yes']}/{v[key]['n']}" for v in rows)
            lines.append(f"Competitors rarely {what} in their visuals ({shares})")
    return lines


def _short(text: str, limit: int = 140) -> str:
    text = _SPACE.sub(" ", text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _searches(conn: sqlite3.Connection, units_by_id: dict[str, dict], count: str = "concepts") -> list[dict]:
    hooks = {
        r["unit_id"]: hook_text(r["payload"])
        for r in conn.execute("SELECT unit_id, payload FROM elements WHERE element = 'hook' AND payload IS NOT NULL")
    }
    out = []
    for s in conn.execute("SELECT * FROM searches ORDER BY created_at DESC, search_id"):
        results = conn.execute(
            "SELECT r.unit_id, r.relevance, r.role, r.rank, a.brand FROM search_results r "
            "LEFT JOIN variants v ON v.variant_id = r.unit_id LEFT JOIN ads a ON a.record_id = v.record_id "
            "WHERE r.search_id = ? AND r.matched = 1 ORDER BY r.rank",
            (s["search_id"],),
        ).fetchall()
        if count == "variants":
            by_brand = Counter(r["brand"] or "(unknown)" for r in results)
        else:  # each concept once; a unit no longer current is its own concept
            seen = {(r["brand"] or "(unknown)", units_by_id[r["unit_id"]]["concept"] if r["unit_id"] in units_by_id
                     else r["unit_id"]) for r in results}
            by_brand = Counter(brand for brand, _ in seen)
        top = []
        for r in results[:TOP_SEARCH_MATCHES]:
            unit = units_by_id.get(r["unit_id"])
            top.append({
                "brand": r["brand"] or "(unknown)", "unit": r["unit_id"], "relevance": r["relevance"],
                "role": r["role"], "hook": _short(hooks.get(r["unit_id"]) or (unit["hook"] if unit else "")),
            })
        out.append({
            "query": s["query"], "created_at": s["created_at"], "candidates": s["candidates"],
            "matches": s["matches"], "by_brand": sorted(([b, n] for b, n in by_brand.items()), key=lambda x: (-x[1], x[0])),
            "top": top,
        })
    return out


def collect(conn: sqlite3.Connection, ws: Workspace, ws_root: Path, *, max_images: int = DEFAULT_MAX_IMAGES,
            resolved: ResolvedPacks | None = None, count: str = "concepts") -> dict:
    """Everything the page shows, as JSON-ready data. count: "concepts" (default) or "variants"."""
    if count not in COUNT_MODES:
        raise ValueError(f"count must be one of {COUNT_MODES}, got {count!r}")
    labels, total, reviewed = current_labels(conn)
    concepts = concept_map(conn)
    units = load_units(conn, labels, concepts)
    counted = counted_units(units, count)

    images: dict[str, str] = {}
    wanted = list(dict.fromkeys((u["img"], u["_thumb_path"]) for u in units if u["img"]))
    for sha, rel in wanted:
        if len(images) >= max_images:
            break
        if sha not in images and (uri := data_uri(ws_root, rel)) is not None:
            images[sha] = uri
    for u in units:
        del u["_thumb_path"]

    by_brand: dict[str, list[dict]] = defaultdict(list)
    for u in units:
        by_brand[u["brand"]].append(u)
    brands = [_brand_profile(name, us[0]["subject"], us, images, count) for name, us in by_brand.items()]
    present_names = set(by_brand)
    for b in ws.brands:  # configured brands without current ads still get a (empty) profile
        if b.name not in present_names:
            brands.append(_brand_profile(b.name, b.role == "subject", [], images, count))
    brands.sort(key=lambda b: (not b["is_subject"], b["name"]))

    counted_by_brand: dict[str, list[dict]] = defaultdict(list)
    for u in counted:
        counted_by_brand[u["brand"]].append(u)
    market = {kind: angle_matrix(counted, kind, angle_options(resolved, ANGLE_KINDS[kind][0]) or [])
              for kind in ANGLE_KINDS}
    visual = [
        {"brand": name, "subject": us[0]["subject"], "product": _rate(us, "shows_product"),
         "faces": _rate(us, "has_human_face")}
        for name, us in sorted(counted_by_brand.items(), key=lambda kv: (not kv[1][0]["subject"], kv[0]))
    ]
    market["visual"] = visual
    market["open_angles"] = _open_angles(market, visual)

    questions = {}
    for qid in CHOICE_QUESTIONS:
        options, defs = _choice_options(resolved, qid)
        questions[qid] = {"title": _title(qid), "options": options, "defs": defs,
                          "fallbacks": [o for o in options if o in FALLBACK_OPTIONS]}
    for kind, (qid, _) in ANGLE_KINDS.items():
        questions[f"{kind}s_present"] = {"title": f"{kind.capitalize()}s present", "options": [],
                                         "defs": _choice_options(resolved, qid)[1], "fallbacks": []}
    for qid in RATE_QUESTIONS:
        questions[qid] = {"title": _title(qid), "options": [], "defs": {}, "fallbacks": []}

    firsts = [u["first_seen"] for u in units if u["first_seen"]]
    lasts = [u["last_seen"] for u in units if u["last_seen"]]
    collected = [r[0][:10] for r in conn.execute(
        "SELECT DISTINCT a.last_collected_at FROM ads a JOIN current_variants v ON v.record_id = a.record_id "
        "WHERE a.last_collected_at IS NOT NULL")]
    lo, hi = min(firsts or collected or [None]), max(lasts or collected or [None])
    packs = [
        {"pack_version": r[0], "model": r[1], "judgments": r[2]}
        for r in conn.execute(
            "SELECT c.pack_version, c.model, COUNT(*) FROM (" + judgments_sql(current_variants_only=True)
            + ") c GROUP BY 1, 2 ORDER BY 3 DESC, 1"
        )
    ]
    meta = {
        "workspace": ws.name, "subject": ws.subject.name,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "date_range": [lo, hi] if lo and hi else None,
        "counts": {
            "ads": len({u["record"] for u in units}), "units": len(units),
            "concepts": len({u["concept"] for u in units}),
            "brands": len(by_brand),
            "channels": sorted({u["platform"] for u in units}), "formats": sorted({u["format"] for u in units}),
        },
        "count_mode": count, "unit_label": UNIT_LABELS[count],
        "concepts_missing": sum(1 for u in units if u["id"] not in concepts),
        "packs": packs, "loaded_pack_version": resolved.pack_version if resolved else None,
        "small_sample": [b["name"] for b in brands if 0 < b["ads"] < SMALL_SAMPLE],
        "small_sample_threshold": SMALL_SAMPLE,
        "judgments_total": total, "judgments_reviewed": reviewed,
        "images_embedded": len(images), "images_total": len({sha for sha, _ in wanted}), "max_images": max_images,
    }
    return {
        "meta": meta, "questions": questions, "brands": brands, "market": market, "units": units,
        "images": images, "searches": _searches(conn, {u["id"]: u for u in units}, count),
    }


# --- rendering ----------------------------------------------------------------------------------


def embed_json(obj: Any) -> str:
    """JSON that can sit inside <script type="application/json">: ASCII only (U+2028/2029 and bidi
    controls become \\uXXXX) and <, >, & escaped, so it can never close the block."""
    text = json.dumps(obj, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _static(name: str) -> str:
    return resources.files(STATIC).joinpath("static", name).read_text(encoding="utf-8")


def csp_hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="@@CSP@@">
<meta name="referrer" content="no-referrer">
<title>Competitor ad dashboard</title>
<style>@@CSS@@</style>
</head>
<body>
<header class="top" id="overview"><h1>Competitor ad dashboard</h1><div id="overview-body"></div></header>
<nav class="toc" aria-label="Sections"></nav>
<main>
<section id="profiles" aria-labelledby="h-profiles"><h2 id="h-profiles">Competitor profiles</h2><div class="body"></div></section>
<section id="market" aria-labelledby="h-market"><h2 id="h-market">Market map</h2><div class="body"></div></section>
<section id="gallery" aria-labelledby="h-gallery"><h2 id="h-gallery">Ad gallery</h2><div class="body"></div></section>
<section id="searches" aria-labelledby="h-searches"><h2 id="h-searches">Saved searches</h2><div class="body"></div></section>
</main>
<footer id="method"><h2>Method</h2><div class="body"></div></footer>
<noscript><p>This dashboard needs JavaScript to draw its contents (it makes no network requests).</p></noscript>
<script type="application/json" id="data">@@DATA@@</script>
<script>@@JS@@</script>
</body>
</html>
"""


def render(data: dict) -> str:
    css, js = _static("dashboard.css"), _static("dashboard.js")
    if "</style" in css.lower() or "</script" in js.lower():
        raise ValueError("dashboard static files must not contain closing tags")
    csp = (
        f"default-src 'none'; img-src data:; style-src {csp_hash(css)}; script-src {csp_hash(js)}; "
        "base-uri 'none'; form-action 'none'"
    )
    # Data last: nothing inside it is ever treated as a placeholder.
    page = PAGE.replace("@@CSP@@", csp).replace("@@CSS@@", css).replace("@@JS@@", js)
    return page.replace("@@DATA@@", embed_json(data))


def _default_out(reports: Path) -> Path:
    base = f"dashboard-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    for n in range(1000):
        path = reports / (f"{base}.html" if n == 0 else f"{base}-{n}.html")
        if not path.exists():
            return path
    raise FileExistsError(f"too many dashboards in {reports} for {base}")


def build_dashboard(paths: WorkspacePaths, ws: Workspace, *, out: Path | None = None,
                    max_images: int = DEFAULT_MAX_IMAGES, count: str = "concepts") -> Path:
    resolved = load_packs(ws.packs)
    with database(paths.db) as conn:
        data = collect(conn, ws, paths.root, max_images=max_images, resolved=resolved, count=count)
    html = render(data)
    if out is None:
        reports = paths.root / "reports"
        reports.mkdir(parents=True, exist_ok=True)
        out = _default_out(reports)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    return out
