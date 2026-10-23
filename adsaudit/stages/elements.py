"""elements: turn each current creative unit into the element rows Jev will see.

One unit per current variant (`unit_id = variant_id`); near-duplicate merging is B2. Each unit
gets eight rows (`adsaudit.elements.extract.ELEMENTS`). Payload shapes are documented in the
`adsaudit.elements` package docstring.

- Current only: the `current_variants` / `current_assets` views (migration 0002: shown by the
  ad's newest observation). Element rows for variants that stopped being current are left as
  they are; nothing is deleted.
- Storage: `payload`, `candidates` and `facts` are canonical JSON (sorted keys, compact,
  UTF-8). `payload` is exactly what Jev sees; code facts go in the `facts` column (migration
  0003). `payload_sha256` is the SHA-256 of the stored payload text only (NULL when skipped), so
  a change in facts alone updates `facts` and leaves the hash, and the judgments, as they are.
  Rows are upserted with `ON CONFLICT DO UPDATE`, never `INSERT OR REPLACE`, so judgments keep
  pointing at the same row; a row is written only when one of its stored values changed.
- page and match read the unit's landing page through `ad_pages` (written by the pages
  stage): the variant's own link first, then carousel cards by position. A link whose page URL
  is no longer one of the unit's current (cleaned) links is ignored, so an outdated fetch is
  never judged against new copy; without a usable link the old skip reasons apply.
- One transaction per unit; the stage opens its own, so don't call it inside `transaction()`.
  A unit whose extraction raises is logged to `failures` (error type only, never ad text) and
  the rest continue. Database errors propagate.
- `subject` uses `ws.subject.positioning` and, when `ws.subject.proof_points_path` is set, the
  proof points file (relative paths resolve against the workspace root): one point per line,
  blank lines and `#` headings ignored, list markers stripped, duplicates dropped. Only the first
  MAX_PROOF_POINTS (20) points are kept, stopping before the total would pass
  MAX_PROOF_POINTS_CHARS (2,000 characters), so the subject request stays small.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.elements.extract import (
    FALLBACK_CUTOFFS,
    NON_ENGLISH,
    AssetIn,
    Context,
    Element,
    PageIn,
    UnitIn,
    extract_unit,
)
from adsaudit.errors import UserError
from adsaudit.ops.failures import record_failure
from adsaudit.urls import clean_url

STAGE = "elements"
MAX_PROOF_POINTS_BYTES = 256 * 1024
MAX_PROOF_POINTS = 20
MAX_PROOF_POINTS_CHARS = 2000
_LIST_MARKER = re.compile(r"^(?:[-*•+]|\d+[.)])\s+")


@dataclass
class ElementsReport:
    units: int = 0  # current variants processed
    inserted: int = 0  # element rows created
    updated: int = 0  # element rows rewritten because their content changed
    unchanged: int = 0  # element rows left as they were
    ready: int = 0  # element rows with a payload (what the judge stage will ask about)
    non_english_units: int = 0
    failed: int = 0  # units whose extraction raised (logged to failures)
    skipped: dict[str, int] = field(default_factory=dict)  # element rows per skipped_reason


# --- current variants and assets (the views in 0002 define "current") -------------------------

_CURRENT_VARIANTS = """
    SELECT v.variant_id, v.record_id, v.body, v.headline, v.headlines, v.sender, v.description, v.cta_text, v.display_url,
           COALESCE(v.destination_url_clean, v.destination_url_raw) AS destination_url, v.primary_text_cutoff,
           a.platform, a.sub_platform, a.format, a.brand, a.is_subject_brand, a.is_lead_form
    FROM current_variants v JOIN ads a ON a.record_id = v.record_id
    ORDER BY v.variant_id
"""

_CURRENT_ASSETS = """
    SELECT kind, position, width, height, aspect_ratio, duration_s, transcript, ocr_text,
           card_headline, card_destination_url, sha256, path
    FROM current_assets
    WHERE variant_id = ?
    ORDER BY position, asset_id
"""


_PAGE_LINKS = """
    SELECT ap.link_kind, p.clean_url, p.status, p.title, p.h1, p.hero_text, p.ctas, p.forms, p.proof_blocks,
           p.pricing_present, p.lines
    FROM ad_pages ap
    LEFT JOIN pages p ON p.page_id = ap.page_id
    LEFT JOIN assets s ON s.asset_id = ap.asset_id
    WHERE ap.variant_id = ?
    ORDER BY ap.asset_id IS NOT NULL, s.position, ap.asset_id
"""


def _json_list(raw: str | None) -> tuple:
    value = json.loads(raw) if raw else []
    return tuple(value) if isinstance(value, list) else ()


def _linked_page(conn: sqlite3.Connection, variant_id: str, is_lead_form: bool, urls: set[str]) -> PageIn | None:
    """The unit's landing page from ad_pages: the variant's own link first, then carousel cards
    by position. A link to a URL the unit no longer points at (the destination changed since
    the pages stage ran) is ignored, as is a lead_form link on an ad that is no longer one."""
    for r in conn.execute(_PAGE_LINKS, (variant_id,)):
        if r["link_kind"] == "lead_form" and is_lead_form:
            return PageIn(status="none")
        if r["link_kind"] == "destination" and r["status"] and r["clean_url"] in urls:
            return PageIn(
                status=r["status"], title=r["title"], h1=r["h1"], hero_text=r["hero_text"],
                ctas=_json_list(r["ctas"]), forms=_json_list(r["forms"]), proof_blocks=_json_list(r["proof_blocks"]),
                pricing_present=bool(r["pricing_present"]), lines=_json_list(r["lines"]),
            )
    return None


def _current_units(conn: sqlite3.Connection) -> list[UnitIn]:
    units = []
    for v in conn.execute(_CURRENT_VARIANTS).fetchall():
        assets = tuple(
            AssetIn(**dict(a)) for a in conn.execute(_CURRENT_ASSETS, (v["variant_id"],)).fetchall()
        )
        urls = {clean_url(u) for u in (v["destination_url"], *(a.card_destination_url for a in assets))} - {None}
        page = _linked_page(conn, v["variant_id"], bool(v["is_lead_form"]), urls)
        units.append(
            UnitIn(
                unit_id=v["variant_id"], record_id=v["record_id"], variant_id=v["variant_id"],
                platform=v["platform"], sub_platform=v["sub_platform"], format=v["format"], brand=v["brand"],
                is_subject_brand=bool(v["is_subject_brand"]), is_lead_form=bool(v["is_lead_form"]),
                body=v["body"], headline=v["headline"], description=v["description"], cta_text=v["cta_text"],
                display_url=v["display_url"], destination_url=v["destination_url"],
                primary_text_cutoff=v["primary_text_cutoff"], assets=assets,
                headlines=tuple(json.loads(v["headlines"])) if v["headlines"] else (), sender=v["sender"],
                page=page,
            )
        )
    return units


# --- proof points ------------------------------------------------------------------------------


def load_proof_points(ws: Workspace, ws_root: Path | None) -> tuple[str, ...]:
    """The approved proof points file as a tuple of points; () when none is configured."""
    configured = ws.subject.proof_points_path
    if not configured:
        return ()
    path = Path(configured).expanduser()
    if not path.is_absolute():
        if ws_root is None:
            raise UserError(
                f"subject.proof_points_path {configured!r} is relative, but no workspace root was given to resolve it"
            )
        path = Path(ws_root) / path
    try:
        if path.stat().st_size > MAX_PROOF_POINTS_BYTES:
            raise UserError(f"Proof points file {path} is larger than {MAX_PROOF_POINTS_BYTES // 1024} KB")
        text = path.read_text(encoding="utf-8-sig")
    except OSError as e:
        raise UserError(f"Can't read the proof points file {path}: {e.strerror or type(e).__name__}") from e
    except UnicodeDecodeError as e:
        raise UserError(f"Proof points file {path} is not UTF-8 text") from e
    points: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        point = _LIST_MARKER.sub("", line).strip()
        if not point or point in points:
            continue
        if len(points) >= MAX_PROOF_POINTS or sum(map(len, points)) + len(point) > MAX_PROOF_POINTS_CHARS:
            break
        points.append(point)
    return tuple(points)


# --- storage -----------------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _row(u: UnitIn, e: Element) -> dict[str, Any]:
    payload = canonical_json(e.payload) if e.payload is not None else None
    return {
        "unit_id": u.unit_id,
        "element": e.element,
        "record_id": u.record_id,
        "variant_id": u.variant_id,
        "payload": payload,
        "extraction_method": e.extraction_method,
        "candidates": canonical_json(e.candidates) if e.candidates is not None else None,
        "skipped_reason": e.skipped_reason,
        "payload_sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest() if payload is not None else None,
        "facts": canonical_json(e.facts) if e.facts is not None and payload is not None else None,
    }


_COMPARED = (
    "record_id", "variant_id", "payload", "extraction_method", "candidates", "skipped_reason", "payload_sha256", "facts",
)

_UPSERT = f"""
    INSERT INTO elements (unit_id, element, {", ".join(_COMPARED)})
    VALUES (:unit_id, :element, {", ".join(":" + c for c in _COMPARED)})
    ON CONFLICT (unit_id, element) DO UPDATE SET
        {", ".join(f"{c} = excluded.{c}" for c in _COMPARED)}
    WHERE {" OR ".join(f"elements.{c} IS NOT excluded.{c}" for c in _COMPARED)}
"""


def _store_unit(conn: sqlite3.Connection, u: UnitIn, elements: list[Element], report: ElementsReport) -> None:
    rows = [_row(u, e) for e in elements]
    with transaction(conn):
        stored = {
            r["element"]: tuple(r[c] for c in _COMPARED)
            for r in conn.execute(f"SELECT element, {', '.join(_COMPARED)} FROM elements WHERE unit_id = ?", (u.unit_id,))
        }
        for row in rows:
            old = stored.get(row["element"])
            if old == tuple(row[c] for c in _COMPARED):
                report.unchanged += 1
                continue
            conn.execute(_UPSERT, row)
            if old is None:
                report.inserted += 1
            else:
                report.updated += 1


# --- stage -------------------------------------------------------------------------------------


def build_elements(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    *,
    ws_root: Path | None = None,
    cutoffs: dict[str, int] | None = None,
) -> ElementsReport:
    """Extract and store elements for every current variant.

    `cutoffs` ({platform: characters}) is merged over FALLBACK_CUTOFFS.
    """
    ctx = Context(
        competitor_names=tuple(b.name for b in ws.brands),
        subject_name=ws.subject.name,
        positioning=ws.subject.positioning,
        proof_points=load_proof_points(ws, ws_root),
        cutoffs={**FALLBACK_CUTOFFS, **(cutoffs or {})},
    )
    report = ElementsReport()
    skipped: Counter[str] = Counter()
    for unit in _current_units(conn):
        report.units += 1
        try:
            elements = extract_unit(unit, ctx)
        except Exception as e:  # noqa: BLE001 - one bad unit must not stop the stage
            report.failed += 1
            record_failure(conn, run_id, STAGE, f"element extraction failed: {type(e).__name__}", "skipped",
                           record=unit.unit_id)
            continue
        _store_unit(conn, unit, elements, report)
        for e in elements:
            if e.skipped_reason:
                skipped[e.skipped_reason] += 1
            else:
                report.ready += 1
        if elements and all(e.skipped_reason == NON_ENGLISH for e in elements):
            report.non_english_units += 1
    report.skipped = dict(sorted(skipped.items()))
    return report
