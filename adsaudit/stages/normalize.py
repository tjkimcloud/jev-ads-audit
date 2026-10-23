"""normalize: validate canonical raw records and store them as advertisers, ads, variants, assets.

Input is a folder of `*.json` files (not recursive), each holding one RawAd or a list of them.

- Only regular files directly inside the folder are read: symlinks, and anything resolving
  outside the folder, are skipped and logged. Files over MAX_RAW_BYTES are skipped and logged.
- Each file is read once; the same bytes are validated and archived.
- A file that fails validation (bad JSON, duplicate keys, schema errors) is skipped whole and
  logged with the file name and error locations. Field values are never logged: they are
  untrusted ad copy.
- Brand resolution: the advertiser's platform ID must be listed for that platform under some
  brand in workspace.yaml. Unlisted IDs are skipped and logged. Listed but unverified IDs are
  stored and reported in `NormalizeReport.unverified`.
- Each file is copied to `<workspace>/raw/<run_id>/` (raw stays immutable) and the ad keeps the
  copy's workspace-relative path and SHA-256.
- One transaction per file. Nothing is ever deleted.

Re-seeing an ad:
- `first_seen` keeps the earliest date and `last_seen` the latest, whatever the observation order.
- An observation at least as new as the stored one (by `provenance.collected_at`, kept in
  `ads.last_collected_at`) refreshes the ad's fields, `last_observed_run`, the raw path, and its
  variants and assets, which get `last_observed_run` = this run. A None never wipes a stored
  `still_active`, `sub_platform`, `paid_by` or `library_url`.
- An older observation (earlier `collected_at`) only merges the dates; it changes nothing else
  and is counted as `stale`.
- Variants and assets of the newest observation get `last_observed_run` = this run and
  `last_collected_at` = its collected_at. "Current" means both equal the ad's: use the
  `current_variants` / `current_assets` views. That holds even when one run sees an ad twice
  (two files, or twice in one file): the older observation's variants stop being current.
  Observations with the same collected_at count as one snapshot.
- Asset media columns (path, hashes, vision, code features) belong to later stages and are kept
  on update, unless the asset's `source_url` changed: then they are reset to NULL (and OCR text
  and transcript too, unless the new observation provides them). width, height and aspect_ratio
  come from the observation when it gives them; otherwise they are kept for the same source_url
  (the media stage measures them) and reset to NULL for a new one.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from pydantic import ValidationError

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.errors import UserError
from adsaudit.ops.failures import record_failure
from adsaudit.paths import WorkspacePaths
from adsaudit.records import RawAd, RawRecordError, parse_raw_ads
from adsaudit.urls import clean_url

STAGE = "normalize"
MAX_RAW_BYTES = 20 * 1024 * 1024
_MAX_ERRORS_LOGGED = 10


@dataclass
class NormalizeReport:
    files: int = 0
    read: int = 0  # records parsed from valid files
    inserted: int = 0
    updated: int = 0
    invalid: int = 0  # files that failed validation (all their records skipped)
    skipped_unverified: int = 0  # records whose advertiser ID isn't listed in the workspace
    stale: int = 0  # observations older than the stored one: only their dates were merged
    failed: int = 0  # files not stored for other reasons: symlink, too large, unreadable, archive, constraint
    unverified: list[str] = field(default_factory=list)  # stored "platform:id"s marked verified: false


@dataclass(frozen=True)
class _Advertiser:
    brand: str
    kind: str
    verified: bool
    is_subject: bool


def _advertiser_index(ws: Workspace) -> dict[tuple[str, str], _Advertiser]:
    index = {}
    for brand in ws.brands:
        for channel, ids in brand.ids.items():
            for pid in ids:
                index[(channel.value, pid.id)] = _Advertiser(brand.name, pid.kind, pid.verified, brand.role == "subject")
    return index


def _error_summary(exc: ValidationError) -> str:
    """Error locations and types only: never the input values."""
    errors = exc.errors(include_url=False, include_input=False, include_context=False)
    parts = [f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['type']}" for e in errors[:_MAX_ERRORS_LOGGED]]
    more = len(errors) - _MAX_ERRORS_LOGGED
    if more > 0:
        parts.append(f"... and {more} more")
    return "invalid raw record: " + "; ".join(parts)


def _read_capped(path: Path) -> bytes:
    """Read a regular file without following a symlink. Raises ValueError when over the cap."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        data = f.read(MAX_RAW_BYTES + 1)
    if len(data) > MAX_RAW_BYTES:
        raise ValueError(f"larger than {MAX_RAW_BYTES // (1024 * 1024)} MB")
    return data


def _archive(data: bytes, name: str, dest_dir: Path) -> tuple[Path, str]:
    """Write data to dest_dir/name atomically. Returns (dest, sha256). Never overwrites different bytes."""
    digest = hashlib.sha256(data).hexdigest()
    dest = dest_dir / name
    if dest.exists():
        if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise FileExistsError(f"{name} was already archived for this run with different contents")
        return dest, digest
    dest_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest_dir, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return dest, digest


def _utc_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d is not None else None


def _bool(b: bool | None) -> int | None:
    return None if b is None else int(b)


def _upsert_advertiser(conn: sqlite3.Connection, platform: str, platform_id: str, adv: _Advertiser) -> None:
    conn.execute(
        "INSERT INTO advertisers (brand, platform, platform_id, kind, verified, verified_by) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (platform, platform_id) DO UPDATE SET "
        "brand = excluded.brand, kind = excluded.kind, verified = excluded.verified, "
        "verified_by = excluded.verified_by",
        (adv.brand, platform, platform_id, adv.kind, int(adv.verified), "workspace.yaml" if adv.verified else None),
    )


_MERGE_DATES = """
    first_seen = CASE WHEN first_seen IS NULL THEN :first_seen WHEN :first_seen IS NULL THEN first_seen
                      ELSE MIN(first_seen, :first_seen) END,
    last_seen = CASE WHEN last_seen IS NULL THEN :last_seen WHEN :last_seen IS NULL THEN last_seen
                     ELSE MAX(last_seen, :last_seen) END
"""

_INSERT_AD = """
    INSERT INTO ads (
        record_id, platform, sub_platform, brand, advertiser_platform_id, library_url, format, regions,
        first_seen, last_seen, still_active, paid_by, is_thought_leader, is_partnership, is_lead_form,
        is_subject_brand, first_observed_run, last_observed_run, raw_path, raw_sha256, last_collected_at)
    VALUES (
        :record_id, :platform, :sub_platform, :brand, :advertiser_platform_id, :library_url, :format, :regions,
        :first_seen, :last_seen, :still_active, :paid_by, :is_thought_leader, :is_partnership, :is_lead_form,
        :is_subject_brand, :run_id, :run_id, :raw_path, :raw_sha256, :collected_at)
"""

_REFRESH_AD = f"""
    UPDATE ads SET
        sub_platform = COALESCE(:sub_platform, sub_platform),
        brand = :brand,
        advertiser_platform_id = :advertiser_platform_id,
        library_url = COALESCE(:library_url, library_url),
        format = :format,
        regions = :regions,
        still_active = COALESCE(:still_active, still_active),
        paid_by = COALESCE(:paid_by, paid_by),
        is_thought_leader = :is_thought_leader,
        is_partnership = :is_partnership,
        is_lead_form = :is_lead_form,
        is_subject_brand = :is_subject_brand,
        last_observed_run = :run_id,
        raw_path = :raw_path,
        raw_sha256 = :raw_sha256,
        last_collected_at = :collected_at,
        {_MERGE_DATES}
    WHERE record_id = :record_id
"""

_DATES_ONLY = f"UPDATE ads SET {_MERGE_DATES} WHERE record_id = :record_id"

_UPSERT_VARIANT = """
    INSERT INTO variants (
        variant_id, record_id, version_index, body, headline, headlines, sender, description, cta_text, display_url,
        destination_url_raw, destination_url_clean, primary_text_cutoff, last_observed_run, last_collected_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (variant_id) DO UPDATE SET
        body = excluded.body, headline = excluded.headline, headlines = excluded.headlines,
        sender = excluded.sender, description = excluded.description,
        cta_text = excluded.cta_text, display_url = excluded.display_url,
        destination_url_raw = excluded.destination_url_raw,
        destination_url_clean = excluded.destination_url_clean,
        primary_text_cutoff = excluded.primary_text_cutoff,
        last_observed_run = excluded.last_observed_run,
        last_collected_at = excluded.last_collected_at
"""

# In an upsert's SET, `assets.x` is the stored (old) value; all expressions see the old row.
_SAME_SOURCE = "assets.source_url IS excluded.source_url"
_DIMENSIONS = ("width", "height", "aspect_ratio")  # the media stage measures them from the pixels
_MEDIA_COLUMNS = ("path", "thumb_path", "sha256", "phash", "vision_desc", "vision_model", "vision_version", "code_features")
_UPSERT_ASSET = f"""
    INSERT INTO assets (
        asset_id, record_id, variant_id, kind, position, source_url, card_headline, card_destination_url,
        width, height, aspect_ratio, duration_s, transcript, ocr_text, last_observed_run, last_collected_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (asset_id) DO UPDATE SET
        kind = excluded.kind, position = excluded.position, source_url = excluded.source_url,
        card_headline = excluded.card_headline, card_destination_url = excluded.card_destination_url,
        {", ".join(f"{c} = COALESCE(excluded.{c}, CASE WHEN {_SAME_SOURCE} THEN assets.{c} END)" for c in _DIMENSIONS)},
        duration_s = excluded.duration_s,
        transcript = COALESCE(excluded.transcript, CASE WHEN {_SAME_SOURCE} THEN assets.transcript END),
        ocr_text = COALESCE(excluded.ocr_text, CASE WHEN {_SAME_SOURCE} THEN assets.ocr_text END),
        {", ".join(f"{c} = CASE WHEN {_SAME_SOURCE} THEN assets.{c} END" for c in _MEDIA_COLUMNS)},
        last_observed_run = excluded.last_observed_run,
        last_collected_at = excluded.last_collected_at
"""


def _store_ad(
    conn: sqlite3.Connection, ad: RawAd, adv: _Advertiser, run_id: str, raw_path: str, raw_sha256: str
) -> str:
    """Insert or refresh one ad with its variants and assets. Returns "inserted", "updated" or "stale"."""
    record_id = ad.record_id
    collected_at = _utc_iso(ad.provenance.collected_at)
    params = {
        "record_id": record_id, "platform": ad.platform, "sub_platform": ad.sub_platform, "brand": adv.brand,
        "advertiser_platform_id": ad.advertiser.platform_id, "library_url": ad.library_url, "format": ad.format,
        "regions": json.dumps(ad.regions, ensure_ascii=False), "first_seen": _iso(ad.first_seen),
        "last_seen": _iso(ad.last_seen), "still_active": _bool(ad.still_active), "paid_by": ad.paid_by,
        "is_thought_leader": int(ad.flags.thought_leader), "is_partnership": int(ad.flags.partnership),
        "is_lead_form": int(ad.flags.lead_form), "is_subject_brand": int(adv.is_subject), "run_id": run_id,
        "raw_path": raw_path, "raw_sha256": raw_sha256, "collected_at": collected_at,
    }
    row = conn.execute("SELECT last_collected_at FROM ads WHERE record_id = ?", (record_id,)).fetchone()
    if row is None:
        conn.execute(_INSERT_AD, params)
    elif row["last_collected_at"] is not None and collected_at < row["last_collected_at"]:
        conn.execute(_DATES_ONLY, params)  # an older observation: only its dates can add information
        return "stale"
    else:
        conn.execute(_REFRESH_AD, params)

    for vi, variant in enumerate(ad.variants):
        variant_id = f"{record_id}#v{vi}"
        conn.execute(
            _UPSERT_VARIANT,
            (
                variant_id, record_id, vi, variant.body, variant.headline,
                json.dumps(variant.headlines, ensure_ascii=False) if variant.headlines else None, variant.sender,
                variant.description, variant.cta_text,
                variant.display_url, variant.destination_url, clean_url(variant.destination_url),
                variant.primary_text_cutoff, run_id, collected_at,
            ),
        )
        for ai, asset in enumerate(variant.assets):
            ratio = round(asset.width / asset.height, 4) if asset.width and asset.height else None
            conn.execute(
                _UPSERT_ASSET,
                (
                    f"{variant_id}/a{ai}", record_id, variant_id, asset.kind, asset.position, asset.source_url,
                    asset.headline, asset.destination_url, asset.width, asset.height, ratio, asset.duration_s,
                    asset.transcript, asset.ocr_text, run_id, collected_at,
                ),
            )
    return "inserted" if row is None else "updated"


def _fail(conn: sqlite3.Connection, report: NormalizeReport, run_id: str, name: str, error: str) -> None:
    report.failed += 1
    record_failure(conn, run_id, STAGE, error, "skipped", record=name)


def normalize(conn: sqlite3.Connection, ws: Workspace, raw_dir: Path, run_id: str, *, ws_root: Path) -> NormalizeReport:
    raw_dir = Path(raw_dir)
    if not raw_dir.is_dir():
        raise UserError(
            f"No raw ads yet: add JSON files to {raw_dir}, import a CSV with `import-csv`, "
            "or start from the demo with `init NAME --demo`"
        )
    raw_root = raw_dir.resolve()
    archive_dir = WorkspacePaths(Path(ws_root)).raw / run_id
    index = _advertiser_index(ws)
    report = NormalizeReport()
    unverified: set[str] = set()

    for path in sorted(raw_dir.glob("*.json")):
        report.files += 1
        if path.is_symlink() or not path.is_file() or path.resolve().parent != raw_root:
            _fail(conn, report, run_id, path.name, "not a regular file inside the raw folder (symlinks are not followed)")
            continue
        try:
            data = _read_capped(path)
        except ValueError as e:
            _fail(conn, report, run_id, path.name, f"raw file {e}")
            continue
        except OSError as e:
            _fail(conn, report, run_id, path.name, f"unreadable: {e.strerror or type(e).__name__}")
            continue

        try:
            ads = parse_raw_ads(data)
        except ValidationError as e:
            report.invalid += 1
            record_failure(conn, run_id, STAGE, _error_summary(e), "skipped", record=path.name)
            continue
        except RawRecordError as e:
            report.invalid += 1
            record_failure(conn, run_id, STAGE, f"invalid raw file: {e}", "skipped", record=path.name)
            continue
        report.read += len(ads)

        known = []
        for ad in ads:
            adv = index.get((ad.platform, ad.advertiser.platform_id))
            if adv is None:
                report.skipped_unverified += 1
                record_failure(
                    conn, run_id, STAGE,
                    f"advertiser {ad.platform}:{ad.advertiser.platform_id} is not in the workspace; "
                    "add it under a brand's ids in workspace.yaml to keep its ads",
                    "skipped", record=ad.record_id,
                )
                continue
            known.append((ad, adv))
        if not known:
            continue

        try:
            archived, digest = _archive(data, path.name, archive_dir)
        except OSError as e:
            _fail(conn, report, run_id, path.name, f"could not archive raw file: {e.strerror or e}")
            continue
        raw_rel = archived.relative_to(Path(ws_root)).as_posix()

        try:
            with transaction(conn):
                outcomes = []
                for ad, adv in known:
                    _upsert_advertiser(conn, ad.platform, ad.advertiser.platform_id, adv)
                    outcomes.append(_store_ad(conn, ad, adv, run_id, raw_rel, digest))
        except sqlite3.IntegrityError as e:
            _fail(conn, report, run_id, path.name, f"database constraint: {e}")
            continue
        report.inserted += outcomes.count("inserted")
        report.updated += outcomes.count("updated")
        report.stale += outcomes.count("stale")
        unverified.update(f"{ad.platform}:{ad.advertiser.platform_id}" for ad, adv in known if not adv.verified)

    report.unverified = sorted(unverified)
    return report
