"""normalize: validate canonical raw records and store them as advertisers, ads, variants, assets.

Input is a folder of `*.json` files (not recursive), each holding one RawAd or a list of them.

- A file that fails validation is skipped whole and logged as a failure naming the file and the
  error locations. Field values are never logged: they are untrusted ad copy.
- Brand resolution: the advertiser's platform ID must be listed for that platform under some
  brand in workspace.yaml. Unlisted IDs are skipped and logged. Listed but unverified IDs are
  stored and reported in `NormalizeReport.unverified`.
- Each file is copied to `<workspace>/raw/<run_id>/` (raw stays immutable) and the ad keeps the
  copy's workspace-relative path and SHA-256.
- One transaction per file. Nothing is ever deleted. Re-seeing an ad refreshes its fields and
  `last_observed_run`; `first_seen` keeps the earliest date, `last_seen` the latest, and
  `still_active` takes the newest observation. Asset media columns (path, hashes, vision, ...)
  are left alone on update: later stages own them.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.errors import UserError
from adsaudit.ops.failures import record_failure
from adsaudit.paths import WorkspacePaths
from adsaudit.records import RawAd, load_raw_ads
from adsaudit.urls import clean_url

STAGE = "normalize"
_MAX_ERRORS_LOGGED = 10


@dataclass
class NormalizeReport:
    files: int = 0
    read: int = 0  # records parsed from valid files
    inserted: int = 0
    updated: int = 0
    invalid: int = 0  # files that failed validation (all their records skipped)
    skipped_unverified: int = 0  # records whose advertiser ID isn't listed in the workspace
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


def _archive(src: Path, dest_dir: Path) -> tuple[Path, str]:
    """Copy src into dest_dir atomically. Returns (dest, sha256). Never overwrites different bytes."""
    data = src.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    dest = dest_dir / src.name
    if dest.exists():
        if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise FileExistsError(f"{dest.name} was already archived for this run with different contents")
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


def _upsert_advertiser(conn: sqlite3.Connection, platform: str, platform_id: str, adv: _Advertiser) -> None:
    conn.execute(
        "INSERT INTO advertisers (brand, platform, platform_id, kind, verified, verified_by) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (platform, platform_id) DO UPDATE SET "
        "brand = excluded.brand, kind = excluded.kind, verified = excluded.verified, "
        "verified_by = excluded.verified_by",
        (adv.brand, platform, platform_id, adv.kind, int(adv.verified), "workspace.yaml" if adv.verified else None),
    )


def _iso(d) -> str | None:
    return d.isoformat() if d is not None else None


def _bool(b: bool | None) -> int | None:
    return None if b is None else int(b)


def _upsert_ad(
    conn: sqlite3.Connection, ad: RawAd, adv: _Advertiser, run_id: str, raw_path: str, raw_sha256: str
) -> bool:
    """Insert or refresh one ad. Returns True if it was new."""
    record_id = ad.record_id
    existed = conn.execute("SELECT 1 FROM ads WHERE record_id = ?", (record_id,)).fetchone() is not None
    conn.execute(
        """
        INSERT INTO ads (
            record_id, platform, sub_platform, brand, advertiser_platform_id, library_url, format, regions,
            first_seen, last_seen, still_active, paid_by, is_thought_leader, is_partnership, is_lead_form,
            is_subject_brand, first_observed_run, last_observed_run, raw_path, raw_sha256)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (record_id) DO UPDATE SET
            sub_platform = excluded.sub_platform,
            brand = excluded.brand,
            advertiser_platform_id = excluded.advertiser_platform_id,
            library_url = COALESCE(excluded.library_url, ads.library_url),
            format = excluded.format,
            regions = excluded.regions,
            first_seen = CASE
                WHEN ads.first_seen IS NULL THEN excluded.first_seen
                WHEN excluded.first_seen IS NULL THEN ads.first_seen
                ELSE MIN(ads.first_seen, excluded.first_seen) END,
            last_seen = CASE
                WHEN ads.last_seen IS NULL THEN excluded.last_seen
                WHEN excluded.last_seen IS NULL THEN ads.last_seen
                ELSE MAX(ads.last_seen, excluded.last_seen) END,
            still_active = excluded.still_active,
            paid_by = excluded.paid_by,
            is_thought_leader = excluded.is_thought_leader,
            is_partnership = excluded.is_partnership,
            is_lead_form = excluded.is_lead_form,
            is_subject_brand = excluded.is_subject_brand,
            last_observed_run = excluded.last_observed_run,
            raw_path = excluded.raw_path,
            raw_sha256 = excluded.raw_sha256
        """,
        (
            record_id, ad.platform, ad.sub_platform, adv.brand, ad.advertiser.platform_id, ad.library_url,
            ad.format, json.dumps(ad.regions, ensure_ascii=False), _iso(ad.first_seen), _iso(ad.last_seen),
            _bool(ad.still_active), ad.paid_by, int(ad.flags.thought_leader), int(ad.flags.partnership),
            int(ad.flags.lead_form), int(adv.is_subject), run_id, run_id, raw_path, raw_sha256,
        ),
    )
    for vi, variant in enumerate(ad.variants):
        variant_id = f"{record_id}#v{vi}"
        conn.execute(
            """
            INSERT INTO variants (
                variant_id, record_id, version_index, body, headline, description, cta_text, display_url,
                destination_url_raw, destination_url_clean, primary_text_cutoff)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (variant_id) DO UPDATE SET
                body = excluded.body, headline = excluded.headline, description = excluded.description,
                cta_text = excluded.cta_text, display_url = excluded.display_url,
                destination_url_raw = excluded.destination_url_raw,
                destination_url_clean = excluded.destination_url_clean,
                primary_text_cutoff = excluded.primary_text_cutoff
            """,
            (
                variant_id, record_id, vi, variant.body, variant.headline, variant.description, variant.cta_text,
                variant.display_url, variant.destination_url, clean_url(variant.destination_url),
                variant.primary_text_cutoff,
            ),
        )
        for ai, asset in enumerate(variant.assets):
            ratio = round(asset.width / asset.height, 4) if asset.width and asset.height else None
            conn.execute(
                """
                INSERT INTO assets (
                    asset_id, record_id, variant_id, kind, position, source_url, width, height, aspect_ratio,
                    duration_s, transcript, ocr_text)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (asset_id) DO UPDATE SET
                    kind = excluded.kind, position = excluded.position, source_url = excluded.source_url,
                    width = excluded.width, height = excluded.height, aspect_ratio = excluded.aspect_ratio,
                    duration_s = excluded.duration_s,
                    transcript = COALESCE(excluded.transcript, assets.transcript),
                    ocr_text = COALESCE(excluded.ocr_text, assets.ocr_text)
                """,
                (
                    f"{variant_id}/a{ai}", record_id, variant_id, asset.kind, asset.position, asset.source_url,
                    asset.width, asset.height, ratio, asset.duration_s, asset.transcript, asset.ocr_text,
                ),
            )
    return not existed


def normalize(conn: sqlite3.Connection, ws: Workspace, raw_dir: Path, run_id: str, *, ws_root: Path) -> NormalizeReport:
    raw_dir = Path(raw_dir)
    if not raw_dir.is_dir():
        raise UserError(f"Raw folder {raw_dir} doesn't exist")
    archive_dir = WorkspacePaths(Path(ws_root)).raw / run_id
    index = _advertiser_index(ws)
    report = NormalizeReport()
    unverified: set[str] = set()

    for path in sorted(p for p in raw_dir.glob("*.json") if p.is_file()):
        report.files += 1
        try:
            ads = load_raw_ads(path)
        except ValidationError as e:
            report.invalid += 1
            record_failure(conn, run_id, STAGE, _error_summary(e), "skipped", record=path.name)
            continue
        except OSError as e:
            report.invalid += 1
            record_failure(conn, run_id, STAGE, f"unreadable: {e.strerror or type(e).__name__}", "skipped",
                           record=path.name)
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
            archived, digest = _archive(path, archive_dir)
        except OSError as e:
            record_failure(conn, run_id, STAGE, f"could not archive raw file: {e}", "skipped", record=path.name)
            continue
        raw_rel = archived.relative_to(Path(ws_root)).as_posix()

        try:
            with transaction(conn):
                inserted = 0
                for ad, adv in known:
                    _upsert_advertiser(conn, ad.platform, ad.advertiser.platform_id, adv)
                    inserted += _upsert_ad(conn, ad, adv, run_id, raw_rel, digest)
        except sqlite3.IntegrityError as e:
            record_failure(conn, run_id, STAGE, f"database constraint: {e}", "skipped", record=path.name)
            continue
        report.inserted += inserted
        report.updated += len(known) - inserted
        unverified.update(f"{ad.platform}:{ad.advertiser.platform_id}" for ad, adv in known if not adv.verified)

    report.unverified = sorted(unverified)
    return report
