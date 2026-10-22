"""media: download each current image asset and prepare it for Jev's image input.

Which assets: current ones (the `current_assets` view) of kind image, carousel_card,
document_page or logo, plus video assets whose source_url path ends like an image (a poster
frame). Videos themselves are not downloaded.

For each asset, in asset_id order:

- no source_url: counted as skipped_no_url.
- already prepared (path and thumb_path set and both files present): counted as unchanged, no
  network. normalize clears the media columns when an asset's source_url changes, so a set path
  always belongs to the current URL.
- otherwise the image comes from, in order: an asset handled earlier in this call with the same
  URL; another asset in the database with the same URL whose files are present; a download
  (`adsaudit.imaging.download`, at most `limit` download attempts per call). It is prepared
  (`adsaudit.imaging.prepare`) and written, content-addressed, to
  `<workspace>/media/<sha256[:2]>/<sha256>.jpg` with its thumbnail at
  `<workspace>/media/thumbs/<sha256>.jpg` (sha256 of the prepared JPEG).
- The asset row gets path, thumb_path (workspace-relative, POSIX), sha256, phash and the source
  creative's width, height and aspect_ratio. If the result equals what the row already had
  (a re-download after the file went missing) it counts as unchanged, else as prepared.
- Failures are logged to the failures table (stage "media", record = asset_id) with the host
  only, never the URL; outcome marked_missing or skipped as DownloadError/PrepareError decide.
  The asset's media columns stay NULL, so the next run tries again. A URL that failed is not
  tried again in the same call: other assets with that URL get the same failure.

The visual-element step finds a unit's prepared image with `prepared_image_path`.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from adsaudit.config.schema import Workspace
from adsaudit.db.connection import transaction
from adsaudit.imaging.download import Downloader, DownloadError, host_of
from adsaudit.imaging.prepare import PrepareError, PreparedImage, prepare_image
from adsaudit.ops.failures import record_failure

STAGE = "media"
IMAGE_KINDS = ("image", "carousel_card", "document_page", "logo")
POSTER_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif")
MEDIA_DIR = "media"


@dataclass
class MediaReport:
    downloaded: int = 0  # successful HTTP fetches
    prepared: int = 0  # assets whose media columns were written with a new result
    unchanged: int = 0  # assets already prepared (or re-prepared to the same file)
    failed: int = 0
    skipped_no_url: int = 0

    def summary(self) -> str:
        return (
            f"media: downloaded {self.downloaded}, prepared {self.prepared}, unchanged {self.unchanged}, "
            f"failed {self.failed}, skipped_no_url {self.skipped_no_url}"
        )


@dataclass(frozen=True)
class _Stored:
    """A prepared image already on disk, as the asset columns record it."""

    path: str
    thumb_path: str
    sha256: str
    phash: str
    width: int | None
    height: int | None
    aspect_ratio: float | None


def default_downloader() -> Downloader:
    return Downloader()


def _looks_like_image_url(url: str) -> bool:
    try:
        return urlsplit(url).path.lower().endswith(POSTER_SUFFIXES)
    except ValueError:
        return False


def _eligible(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT asset_id, kind, source_url, path, thumb_path, sha256, phash, width, height, aspect_ratio "
        "FROM current_assets ORDER BY asset_id"
    ).fetchall()
    return [
        r for r in rows
        if r["kind"] in IMAGE_KINDS or (r["kind"] == "video" and r["source_url"] and _looks_like_image_url(r["source_url"]))
    ]


def _present(root: Path, rel: str | None) -> bool:
    if not rel:
        return False
    parts = PurePosixPath(rel).parts
    if not parts or parts[0] != MEDIA_DIR or ".." in parts:
        return False
    return (root / rel).is_file()


def _stored(row) -> _Stored | None:
    if row["path"] and row["thumb_path"] and row["sha256"]:
        return _Stored(row["path"], row["thumb_path"], row["sha256"], row["phash"], row["width"], row["height"],
                       row["aspect_ratio"])
    return None


def _stored_for_url(conn: sqlite3.Connection, root: Path, url: str) -> _Stored | None:
    for row in conn.execute(
        "SELECT path, thumb_path, sha256, phash, width, height, aspect_ratio FROM assets "
        "WHERE source_url = ? AND path IS NOT NULL AND thumb_path IS NOT NULL AND sha256 IS NOT NULL",
        (url,),
    ):
        if _present(root, row["path"]) and _present(root, row["thumb_path"]):
            return _stored(row)
    return None


def _write_atomic(dest: Path, data: bytes) -> None:
    """Content-addressed: an existing file with this name already holds these bytes."""
    if dest.is_file() and dest.stat().st_size == len(data):
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-", suffix=dest.suffix)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _save(root: Path, img: PreparedImage) -> _Stored:
    path = f"{MEDIA_DIR}/{img.sha256[:2]}/{img.sha256}.jpg"
    thumb = f"{MEDIA_DIR}/thumbs/{img.sha256}.jpg"
    _write_atomic(root / path, img.data)
    _write_atomic(root / thumb, img.thumb)
    return _Stored(path, thumb, img.sha256, img.phash, img.width, img.height, img.aspect_ratio)


def _store_row(conn: sqlite3.Connection, asset_id: str, url: str, s: _Stored) -> None:
    # Guarded by source_url: if the URL changed meanwhile, the result belongs to the old one.
    with transaction(conn):
        conn.execute(
            "UPDATE assets SET path = ?, thumb_path = ?, sha256 = ?, phash = ?, width = ?, height = ?, "
            "aspect_ratio = ? WHERE asset_id = ? AND source_url = ?",
            (s.path, s.thumb_path, s.sha256, s.phash, s.width, s.height, s.aspect_ratio, asset_id, url),
        )


def _record_failure(conn, run_id: str, asset_id: str, error: str, outcome: str) -> None:
    record_failure(conn, run_id, STAGE, error, outcome, record=asset_id)


def fetch_media(
    conn: sqlite3.Connection,
    ws: Workspace,
    run_id: str,
    *,
    ws_root: Path,
    limit: int | None = None,
    downloader: Downloader | None = None,
) -> MediaReport:
    root = Path(ws_root)
    dl = downloader or default_downloader()
    report = MediaReport()
    done: dict[str, _Stored] = {}  # URL -> result, so one call fetches each URL once
    failed: dict[str, tuple[str, str]] = {}  # URL -> (error, outcome): not retried within a call
    attempts = 0
    for row in _eligible(conn):
        asset_id, url = row["asset_id"], row["source_url"]
        if not url:
            report.skipped_no_url += 1
            continue
        current = _stored(row)
        if current and _present(root, current.path) and _present(root, current.thumb_path):
            report.unchanged += 1
            continue
        if url in failed:
            report.failed += 1
            _record_failure(conn, run_id, asset_id, *failed[url])
            continue

        result = done.get(url) or _stored_for_url(conn, root, url)
        if result is None:
            if limit is not None and attempts >= limit:
                continue
            attempts += 1
            try:
                data = dl.fetch(url)
                report.downloaded += 1
                result = _save(root, prepare_image(data))
            except DownloadError as e:
                failed[url] = (str(e), e.outcome)
            except PrepareError as e:
                failed[url] = (f"{host_of(url)}: {e}", "marked_missing")
            if url in failed:
                report.failed += 1
                _record_failure(conn, run_id, asset_id, *failed[url])
                continue
        done[url] = result

        if current == result:
            report.unchanged += 1
            continue
        _store_row(conn, asset_id, url, result)
        report.prepared += 1
    return report


def prepared_image_path(conn: sqlite3.Connection, ws_root: Path, unit_id: str) -> Path | None:
    """The absolute path of a creative unit's prepared image (unit = variant in B1): its first
    current asset by position that has one, logos last, or None. The file is a JPEG within Jev's
    limits."""
    for row in conn.execute(
        "SELECT path FROM current_assets WHERE variant_id = ? AND path IS NOT NULL "
        "ORDER BY kind = 'logo', position, asset_id",
        (unit_id,),
    ):
        if _present(Path(ws_root), row["path"]):
            return Path(ws_root) / row["path"]
    return None
