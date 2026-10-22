"""CSV/spreadsheet import: the fallback source for every platform.

`csv_to_raw(csv_path, platform, out_dir)` turns a CSV with the columns in REQUIRED_COLUMNS into
canonical RawAd JSON files (one per ad) that the normalize stage reads.

- Read as UTF-8 with or without a BOM (Excel's "CSV UTF-8" adds one). Extra columns are ignored.
- Rows sharing a `library_id` become variants of one ad, in row order. Ad-level fields come from
  the ad's first row. `image_url` becomes the variant's single image asset; `regions` is
  semicolon-separated. Windows line breaks inside cells become "\\n".
- Optional column `is_thought_leader` (true/false, 1/0, yes/no, any case; empty = false) sets the
  ad's flags.thought_leader: a LinkedIn Thought Leader ad, posted from an employee's profile and
  "Promoted by" the company. Like other ad-level fields it comes from the ad's first row. An
  `author` column is accepted but not stored (the schema has no author field yet).
- All rows are validated before anything is written. Problems raise UserError naming the row
  number (as a spreadsheet shows it, header = row 1) and the column, never the cell value.
"""

from __future__ import annotations

import csv
import hashlib
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args

from pydantic import ValidationError

from adsaudit.errors import UserError
from adsaudit.records import Platform, RawAd, dump_raw_ad

REQUIRED_COLUMNS = (
    "library_id", "advertiser_platform_id", "advertiser_name", "format", "library_url", "first_seen",
    "last_seen", "still_active", "body", "headline", "description", "cta_text", "destination_url",
    "image_url", "regions",
)
ADAPTER_VERSION = "csv_import/1"
_VARIANT_FIELDS = ("body", "headline", "description", "cta_text", "destination_url")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_MAX_PROBLEMS = 20
OPTIONAL_COLUMNS = ("is_thought_leader", "author")
_TRUE = {"true", "1", "yes"}
_FALSE = {"false", "0", "no"}


def _cell(row: dict, column: str) -> str | None:
    value = row.get(column)
    if value is None:
        return None
    value = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    return value or None


def _variant(row: dict) -> dict:
    variant = {f: _cell(row, f) for f in _VARIANT_FIELDS}
    image = _cell(row, "image_url")
    variant["assets"] = [{"kind": "image", "position": 0, "source_url": image}] if image else []
    return variant


def _flag(row: dict, column: str) -> bool | None:
    """A yes/no cell -> bool (empty or missing -> False); None when the value isn't recognised."""
    value = (_cell(row, column) or "false").casefold()
    return True if value in _TRUE else False if value in _FALSE else None


def _record(platform: str, rows: list[dict], source_name: str, collected_at: str) -> dict:
    first = rows[0]
    return {
        "platform": platform,
        "library_id": _cell(first, "library_id"),
        "advertiser": {"name": _cell(first, "advertiser_name"), "platform_id": _cell(first, "advertiser_platform_id")},
        "library_url": _cell(first, "library_url"),
        "format": _cell(first, "format"),
        "regions": [r.strip() for r in (_cell(first, "regions") or "").split(";") if r.strip()],
        "first_seen": _cell(first, "first_seen"),
        "last_seen": _cell(first, "last_seen"),
        "still_active": _cell(first, "still_active"),
        "flags": {"thought_leader": bool(_flag(first, "is_thought_leader"))},
        "variants": [_variant(r) for r in rows],
        "provenance": {
            "source": "csv", "adapter_version": ADAPTER_VERSION, "collected_at": collected_at,
            "filters": {"file": source_name},
        },
    }


_FIELD_TO_COLUMN = {"name": "advertiser_name", "platform_id": "advertiser_platform_id", "source_url": "image_url"}


def _problems(exc: ValidationError, row_numbers: list[int]) -> list[str]:
    """'row N: column: error type' for each error. Variant errors map to their own row."""
    out = []
    for err in exc.errors(include_url=False, include_input=False, include_context=False):
        loc = list(err["loc"])
        row = row_numbers[0]
        if loc[:1] == ["variants"] and len(loc) > 1 and isinstance(loc[1], int):
            row = row_numbers[loc[1]]
        field = next((str(p) for p in reversed(loc) if isinstance(p, str) and p not in ("variants", "assets")), "?")
        out.append(f"row {row}: {_FIELD_TO_COLUMN.get(field, field)}: {err['type']}")
    return out


def _filenames(platform: str, library_ids: list[str], existing: set[str] = frozenset()) -> dict[str, str]:
    """A file name per library ID. IDs that would collide on a case-insensitive filesystem
    (macOS, Windows), e.g. "ABC" and "abc", all get a hash suffix, so no file overwrites another.
    `existing` holds names already in the output folder: a name that differs from one of them
    only by case gets the suffix too (the exact same name is the same ad, re-imported)."""
    safe = {lid: _UNSAFE.sub("_", lid).lstrip(".") or "ad" for lid in library_ids}
    folded: dict[str, int] = {}
    for name in safe.values():
        folded[name.casefold()] = folded.get(name.casefold(), 0) + 1
    on_disk = {n.casefold(): n for n in existing}
    out = {}
    for lid, name in safe.items():
        plain = f"{platform}_{name}.json"
        clash = on_disk.get(plain.casefold())
        if name != lid or folded[name.casefold()] > 1 or (clash is not None and clash != plain):
            name += "-" + hashlib.sha256(lid.encode("utf-8")).hexdigest()[:8]
        out[lid] = f"{platform}_{name}.json"
    return out


def csv_to_raw(csv_path: Path, platform: str, out_dir: Path, *, collected_at: str | None = None) -> int:
    """Write one RawAd JSON file per ad into out_dir. Returns the number of ads written."""
    csv_path, out_dir = Path(csv_path), Path(out_dir)
    if platform not in get_args(Platform):
        raise UserError(f"Unknown platform {platform!r}; expected one of {', '.join(get_args(Platform))}")
    collected_at = collected_at or datetime.now(UTC).isoformat(timespec="seconds")

    try:
        with csv_path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            header = [h.strip() for h in (reader.fieldnames or [])]
            missing = [c for c in REQUIRED_COLUMNS if c not in header]
            if missing:
                raise UserError(f"{csv_path.name} is missing required columns: {', '.join(missing)}")
            reader.fieldnames = header
            groups: dict[str, list[tuple[int, dict]]] = {}
            problems = []
            # Spreadsheet row numbers: the header is row 1, and a cell with line breaks is still one row.
            for row_number, row in enumerate(reader, start=2):
                library_id = _cell(row, "library_id")
                if library_id is None:
                    problems.append(f"row {row_number}: library_id: missing")
                    continue
                if _flag(row, "is_thought_leader") is None:
                    problems.append(f"row {row_number}: is_thought_leader: expected true/false, 1/0 or yes/no")
                groups.setdefault(library_id, []).append((row_number, row))
    except UnicodeDecodeError:
        raise UserError(f"{csv_path.name} must be UTF-8 encoded (in Excel: Save As > CSV UTF-8)") from None
    except FileNotFoundError:
        raise UserError(f"CSV file {csv_path} doesn't exist") from None

    records = []
    for library_id, numbered in groups.items():
        rows = [r for _, r in numbered]
        try:
            records.append(RawAd.model_validate(_record(platform, rows, csv_path.name, collected_at)))
        except ValidationError as e:
            problems.extend(_problems(e, [n for n, _ in numbered]))
    if problems:
        shown = problems[:_MAX_PROBLEMS]
        if len(problems) > _MAX_PROBLEMS:
            shown.append(f"... and {len(problems) - _MAX_PROBLEMS} more")
        raise UserError(f"{csv_path.name} has invalid rows:\n  " + "\n  ".join(shown))

    out_dir.mkdir(parents=True, exist_ok=True)
    existing = {p.name for p in out_dir.iterdir()}
    names = _filenames(platform, [ad.library_id for ad in records], existing)
    for ad in records:
        (out_dir / names[ad.library_id]).write_text(dump_raw_ad(ad), encoding="utf-8", newline="\n")
    return len(records)
