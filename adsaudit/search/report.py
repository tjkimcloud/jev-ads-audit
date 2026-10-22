"""Search results: the judged angles of each match, the angle summary, and the report files.

Angles come from existing *current* judgments (state_sha256 = the element's payload_sha256; the
newest such judgment per question wins). A search never triggers judging: a match without any of
these judgments is shown as "not judged".

Angle summary (computed in code, never by Jev). By default it counts concepts (count="concepts"):
the matches of one concept (adsaudit.stages.concepts: the same creative under several library
records) count once, through the concept's representative when it matched, else through its
best-ranked matching variant; a variant not yet grouped is a concept of its own. count="variants"
counts every matching variant. The match list itself always shows every variant.
  - matches per brand (all matches, the subject brand's included);
  - distributions of main_promise, primary_pain, offer_type and proof_in_copy over the judged
    competitor matches;
  - unused angles: the promise and pain options of the loaded packs (fallbacks such as other and
    unclear left out) that no judged competitor match expresses. An ad expresses its
    main_promise / primary_pain choice, plus every option whose promises_present.<option> /
    pains_present.<option> noul is above 0.5. With no judged competitor
    match the unused angles are unknown (None), not "everything".

Files: <ws_root>/reports/search-<slug>-<UTC timestamp>.md and .csv (same stem). Markdown cells go
through eval's md_cell plus escaping of [ ] ( ) ! and backticks (so ad copy can't become a link,
an image that a viewer loads from a remote server, or code); CSV cells through the export's
formula guard. When nothing matched, the report lists the closest ads instead.
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from adsaudit.export.csv_export import guard_cell
from adsaudit.packs import FALLBACK_OPTIONS, ResolvedPacks
from adsaudit.search.index import Unit
from adsaudit.stages.eval import md_cell

ANGLE_QUESTIONS = ("hook_type", "primary_pain", "main_promise", "offer_type", "proof_in_copy", "primary_persona")
DISTRIBUTION_QUESTIONS = ("main_promise", "primary_pain", "offer_type", "proof_in_copy")
# kind -> (choice question, noul_per_option prefix)
ANGLE_KINDS = {"promise": ("main_promise", "promises_present."), "pain": ("primary_pain", "pains_present.")}
PRESENT_THRESHOLD = 0.5
HOOK_CHARS = 90
HOOK_FIELDS = (
    "text", "headline", "opening_line", "card_headline", "image_text", "on_screen_text",
    "transcript_opening", "cover_text", "largest_text",
)
NOT_JUDGED = "not judged"
COUNT_MODES = ("concepts", "variants")
UNIT_LABELS = {"concepts": "concepts", "variants": "ads"}
_SPACE = re.compile(r"\s+")
_SLUG_JUNK = re.compile(r"[^a-z0-9]+")


@dataclass
class Match:
    unit: Unit
    relevance: float | None  # None for keyword-only searches
    role: str | None
    rank: int = 0
    hook: str = ""
    angles: dict[str, str | None] = field(default_factory=lambda: dict.fromkeys(ANGLE_QUESTIONS))
    present: dict[str, dict[str, float]] = field(default_factory=lambda: {k: {} for k in ANGLE_KINDS})

    @property
    def judged(self) -> bool:
        return any(v is not None for v in self.angles.values()) or any(self.present.values())

    def angle(self, qid: str) -> str:
        if not self.judged:
            return NOT_JUDGED
        return self.angles.get(qid) or "-"


@dataclass
class AngleSummary:
    by_brand: list[tuple[str, int]]
    competitor_matches: int
    judged_competitor_matches: int
    distributions: dict[str, list[tuple[str, int]]]
    unused: dict[str, list[str] | None]
    count_mode: str = "concepts"

    @property
    def unit_label(self) -> str:
        return UNIT_LABELS[self.count_mode]


def _snippet(text: str, limit: int = HOOK_CHARS) -> str:
    text = _SPACE.sub(" ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _value(qid: str, answer_json: str | None) -> str | float | None:
    try:
        answer = json.loads(answer_json) if answer_json else None
    except ValueError:
        return None
    if not isinstance(answer, dict):
        return None
    if answer.get("type") == "noul":
        p = answer.get("noul")
        return float(p) if isinstance(p, (int, float)) and not isinstance(p, bool) else None
    choice = answer.get("choice")
    return choice if isinstance(choice, str) else None


def hook_text(payload_json: str | None) -> str | None:
    """The hook line of a hook element's payload (first non-empty HOOK_FIELDS value), or None."""
    try:
        payload = json.loads(payload_json) if payload_json else None
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return next((payload[f] for f in HOOK_FIELDS if isinstance(payload.get(f), str) and payload[f].strip()), None)


def expressed(choice: str | None, present: dict[str, float]) -> set[str]:
    """The angles one ad expresses: its primary choice plus every option whose noul is above
    PRESENT_THRESHOLD."""
    out = {o for o, p in present.items() if p > PRESENT_THRESHOLD}
    if choice:
        out.add(choice)
    return out


def _chunks(items: list[str], size: int = 500):
    for i in range(0, len(items), size):
        yield items[i : i + size]


def attach_angles(conn: sqlite3.Connection, matches: list[Match]) -> None:
    """Fill each match's hook snippet, angles and present-angle nouls from current judgments."""
    by_id = {m.unit.unit_id: m for m in matches}
    ids = list(by_id)
    for chunk in _chunks(ids):
        marks = ",".join("?" * len(chunk))
        for r in conn.execute(
            "SELECT j.unit_id, j.question_id, j.answer FROM judgments j JOIN elements e "
            "ON e.unit_id = j.unit_id AND e.element = j.element AND e.payload_sha256 = j.state_sha256 "
            f"WHERE j.unit_id IN ({marks}) ORDER BY j.judgment_id",
            chunk,
        ):
            m, qid = by_id[r["unit_id"]], r["question_id"]
            value = _value(qid, r["answer"])
            if qid in ANGLE_QUESTIONS and isinstance(value, str):
                m.angles[qid] = value
                continue
            for kind, (_, prefix) in ANGLE_KINDS.items():
                if qid.startswith(prefix) and isinstance(value, float):
                    m.present[kind][qid.removeprefix(prefix)] = value
        for r in conn.execute(
            f"SELECT unit_id, payload FROM elements WHERE element = 'hook' AND unit_id IN ({marks}) "
            "AND payload IS NOT NULL",
            chunk,
        ):
            text = hook_text(r["payload"])
            if text:
                by_id[r["unit_id"]].hook = _snippet(text)
    for m in matches:
        if not m.hook:
            pieces = m.unit.pieces()
            m.hook = _snippet(pieces[0]) if pieces else ""


def angle_options(resolved: ResolvedPacks | None, qid: str) -> list[str] | None:
    """The options of choice question qid in the loaded packs, fallbacks (other, unclear, ...) left out."""
    if resolved is None:
        return None
    for questions in resolved.elements.values():
        q = questions.get(qid)
        if q is not None and isinstance(q.criteria, dict):
            return [o for o in q.criteria if o not in FALLBACK_OPTIONS]
    return None


def _sorted_counts(counter: Counter) -> list[tuple[str, int]]:
    return sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))


def one_per_concept(matches: list[Match]) -> list[Match]:
    """One match per concept, in rank order: the representative if it matched, else the best-ranked."""
    groups: dict[str, list[Match]] = {}
    for m in matches:
        groups.setdefault(m.unit.concept_id or m.unit.unit_id, []).append(m)
    return [next((m for m in ms if m.unit.unit_id == m.unit.representative), ms[0]) for ms in groups.values()]


def summarize(matches: list[Match], resolved: ResolvedPacks | None, count: str = "concepts") -> AngleSummary:
    if count not in COUNT_MODES:
        raise ValueError(f"count must be one of {COUNT_MODES}, got {count!r}")
    if count == "concepts":
        matches = one_per_concept(matches)
    competitors = [m for m in matches if not m.unit.is_subject]
    judged = [m for m in competitors if m.judged]
    distributions = {
        qid: _sorted_counts(Counter(m.angles[qid] for m in judged if m.angles.get(qid))) for qid in DISTRIBUTION_QUESTIONS
    }
    unused: dict[str, list[str] | None] = {}
    for kind, (choice_qid, _) in ANGLE_KINDS.items():
        options = angle_options(resolved, choice_qid)
        used: set[str] = set()
        informed = False
        for m in judged:
            # The primary choice always counts; per-option nouls above the threshold add to it.
            if m.angles.get(choice_qid) or m.present[kind]:
                informed = True
                used |= expressed(m.angles.get(choice_qid), m.present[kind])
        unused[kind] = [o for o in options if o not in used] if options is not None and informed else None
    return AngleSummary(
        by_brand=_sorted_counts(Counter(m.unit.brand for m in matches)),
        competitor_matches=len(competitors),
        judged_competitor_matches=len(judged),
        distributions=distributions,
        unused=unused,
        count_mode=count,
    )


# --- files --------------------------------------------------------------------------------------


def slugify(query: str, limit: int = 40) -> str:
    ascii_text = unicodedata.normalize("NFKD", str(query)).encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_JUNK.sub("-", ascii_text.lower()).strip("-")[:limit].strip("-")
    return slug or "query"


def _stem(folder: Path, query: str) -> Path:
    base = f"search-{slugify(query)}-{datetime.now(UTC):%Y%m%dT%H%M%SZ}"
    for n in range(1000):
        stem = folder / (base if n == 0 else f"{base}-{n}")
        if not stem.with_suffix(".md").exists() and not stem.with_suffix(".csv").exists():
            return stem
    raise FileExistsError(f"too many search reports in {folder} for {base}")


def relevance_text(m: Match) -> str:
    return "-" if m.relevance is None else f"{m.relevance:.2f}"


def brand_text(m: Match) -> str:
    return f"{m.unit.brand} (you)" if m.unit.is_subject else m.unit.brand


CSV_COLUMNS = (
    "rank", "brand", "is_subject", "platform", "unit_id", "relevance", "role", "hook",
    *ANGLE_QUESTIONS, "link",
)


def _csv_row(m: Match) -> list:
    return [
        m.rank, m.unit.brand, int(m.unit.is_subject), m.unit.platform, m.unit.unit_id,
        "" if m.relevance is None else round(m.relevance, 4), m.role or "", m.hook,
        *(m.angle(q) for q in ANGLE_QUESTIONS), m.unit.link,
    ]


_MD_LINK_CHARS = re.compile(r"([\[\]()!`])")


def cell(value: object) -> str:
    """md_cell, plus backslash-escaped [ ] ( ) ! and backticks: no links, images or code from ad copy."""
    return _MD_LINK_CHARS.sub(r"\\\1", md_cell(value))


def _md_row(*cells: object) -> str:
    return "| " + " | ".join(cell(c) for c in cells) + " |"


def _md(outcome) -> str:
    s: AngleSummary = outcome.summary
    lines = [
        f"# Ad search: {cell(outcome.query)}",
        "",
        f"- Workspace: {cell(outcome.workspace)}; run {cell(outcome.run_id)}; search {cell(outcome.search_id)}",
        f"- Filters: {cell(outcome.filters_text)}",
        f"- Candidates: {cell(outcome.mode_text)}",
        f"- Jev: {outcome.calls} calls, {outcome.cache_hits} cache hits, {outcome.failed} failed, ${outcome.cost_usd:.4f}",
        "",
        f"## Matches (showing {len(outcome.shown)} of {len(outcome.matches)})",
        "",
    ]
    if outcome.shown:
        lines.append(_md_row("#", "Brand", "Platform", "Relevance", "Role", "Hook", "Offer", "Promise", "Pain",
                             "Proof", "Hook type", "Persona", "Link"))
        lines.append("|" + " --- |" * 13)
        for m in outcome.shown:
            lines.append(_md_row(
                m.rank, brand_text(m), m.unit.platform, relevance_text(m), m.role or "-", m.hook,
                m.angle("offer_type"), m.angle("main_promise"), m.angle("primary_pain"), m.angle("proof_in_copy"),
                m.angle("hook_type"), m.angle("primary_persona"), m.unit.link,
            ))
    else:
        lines.append("No matching ads.")
        if outcome.closest:
            lines += ["", "### Closest ads (below the threshold)", ""]
            lines.append(_md_row("#", "Brand", "Platform", "Relevance", "Role", "Hook", "Link"))
            lines.append("|" + " --- |" * 7)
            for m in outcome.closest:
                lines.append(_md_row(m.rank, brand_text(m), m.unit.platform, relevance_text(m), m.role or "-",
                                     m.hook, m.unit.link))
    if outcome.incomplete:
        lines += ["", f"**Incomplete:** {cell(failure_text(outcome))}"]
    label = s.unit_label
    lines += ["", "## Angle summary", "", f"Counted by {label}"
              + (" (a creative repeated under several ad records counts once)." if label == "concepts" else "."),
              "", "### Matches by brand", ""]
    if s.by_brand:
        lines += [_md_row("Brand", label.capitalize()), "| --- | --- |"]
        lines += [_md_row(brand, n) for brand, n in s.by_brand]
    else:
        lines.append("None.")
    lines += [
        "",
        (
            f"Competitor matches: {s.competitor_matches} {label}, judged: {s.judged_competitor_matches} "
            f"(the others are {NOT_JUDGED}; run the judge stage to include them)."
        ),
    ]
    for qid in DISTRIBUTION_QUESTIONS:
        lines += ["", f"### {qid} (judged competitor matches)", ""]
        if s.distributions[qid]:
            lines += [_md_row("Value", label.capitalize()), "| --- | --- |"]
            lines += [_md_row(value, n) for value, n in s.distributions[qid]]
        else:
            lines.append("No data.")
    lines += ["", "### Unused angles", ""]
    for kind in ANGLE_KINDS:
        lines.append(f"- {kind.capitalize()}s no matching competitor ad expresses: {cell(unused_text(s.unused[kind]))}")
    lines.append("")
    return "\n".join(lines)


def failure_text(outcome) -> str:
    return (
        f"{outcome.failed} of {outcome.candidates} candidates could not be checked by Jev, so this result is "
        "incomplete; rerun the search to retry them (answers already received come from the cache)."
    )


def unused_text(unused: list[str] | None) -> str:
    if unused is None:
        return "unknown (no judged competitor matches)"
    return ", ".join(unused) if unused else "none: every option is used"


def write_reports(reports_dir: Path, outcome) -> tuple[Path, Path]:
    """Write the .md and .csv for a search outcome. Returns (md_path, csv_path)."""
    reports_dir.mkdir(parents=True, exist_ok=True)
    stem = _stem(reports_dir, outcome.query)
    md_path, csv_path = stem.with_suffix(".md"), stem.with_suffix(".csv")
    md_path.write_text(_md(outcome), encoding="utf-8")
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_COLUMNS)
        for m in outcome.matches:
            writer.writerow([guard_cell(v) for v in _csv_row(m)])
    return md_path, csv_path
