"""Private-data guard: keeps workspace data out of the public repo.

Blocks, in anything about to be committed or pushed:
  1. paths that only ever hold private data: any `workspaces/`, `private/`,
     `cache/` or `media/` directory at any depth, `.env` files, databases
  2. archives, office documents and binary files, whose contents can't be
     scanned reliably
  3. files too large to be source code
  4. any term from a blocklist stored OUTSIDE the repo, in file contents, file
     paths, commit and tag messages, and branch/tag names. The blocklist names
     the private brands, so it can't live in the repo itself. Violations name
     a term only as "#N", its position among the blocklist's terms (blank and
     comment lines don't count), never the term itself. A path or ref name
     that contains a term is shown only as a hash salted with the blocklist,
     so CI logs neither leak it nor let anyone dictionary-check it.
     Locally (CI unset), ADSAUDIT_SHOW_PATHS=1 prints them in plain text.

Term matching ignores case, Unicode width variants, spaces and punctuation:
"ZZ-Secret Brand" matches the term "zzsecretbrand". That costs the odd false
positive across word boundaries; failing closed is the point.

Standard library only: this runs inside a bare git hook.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

PRIVATE_DIRS = {"workspaces", "private", "cache", "media"}
SECRETS_ALLOWED = {".env.example"}
DATA_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".parquet")
OPAQUE_SUFFIXES = (
    ".zip", ".gz", ".tgz", ".tar", ".7z", ".rar",
    ".xlsx", ".xls", ".docx", ".doc", ".pptx", ".ppt", ".pdf",
    ".key", ".numbers", ".pages",
)
IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico")
IMAGE_DIRS = {"docs", "examples"}
BINARY_SNIFF_BYTES = 8192
MIN_TERM_LENGTH = 4
MAX_FILE_BYTES = 1_000_000
DEFAULT_BLOCKLIST = Path.home() / ".config" / "adsaudit" / "blocklist.txt"

_SEPARATORS = re.compile(r"[\W_]+")


class BlocklistError(ValueError):
    """The blocklist is misconfigured. Messages never include a term."""


@dataclass(frozen=True)
class Violation:
    path: str
    reason: str


def normalize(text: str) -> str:
    return _SEPARATORS.sub("", unicodedata.normalize("NFKC", text).casefold())


def load_blocklist(path: Path | None = None) -> list[str]:
    if path is None:
        env = os.environ.get("ADSAUDIT_BLOCKLIST")
        if env:
            path = Path(env)
            if not path.is_file():
                raise BlocklistError("ADSAUDIT_BLOCKLIST is set but the file doesn't exist")
        else:
            path = DEFAULT_BLOCKLIST
    if not path.exists():
        return []
    terms = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if len(normalize(line)) < MIN_TERM_LENGTH:
            raise BlocklistError(
                f"blocklist line {number}: term is shorter than {MIN_TERM_LENGTH} letters/digits "
                "once spaces and punctuation are removed; short terms match too much"
            )
        terms.append(line)
    return terms


def _matching_terms(text: str, terms: Iterable[str]) -> list[int]:
    """1-based numbers of the terms found in text, after normalizing both."""
    haystack = normalize(text)
    return [n for n, term in enumerate(terms, start=1) if normalize(term) in haystack]


def _show_plain() -> bool:
    """Local debugging only: never honoured when CI is set."""
    return "CI" not in os.environ and os.environ.get("ADSAUDIT_SHOW_PATHS") == "1"


def _redacted(text: str, terms: Sequence[str], kind: str = "path") -> str:
    if _show_plain():
        return text
    # Keyed by the blocklist, so a public CI log's hash can't be checked
    # against a list of guessed client names.
    key = hashlib.sha256("\n".join(terms).encode("utf-8")).digest()
    digest = hmac.new(key, text.encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()[:10]
    return f"<redacted {kind} {digest}>"


def display_path(path: str, terms: Sequence[str] = ()) -> str:
    """The path as it may be printed: hashed if it contains a blocklist term."""
    return _redacted(path, terms) if _matching_terms(path, terms) else path


def check_path(path: str, terms: Sequence[str] = ()) -> list[Violation]:
    pure = PurePosixPath(path)
    name = pure.name.casefold()
    path_terms = _matching_terms(path, terms)
    shown = _redacted(path, terms) if path_terms else path

    violations = [Violation(shown, f"path contains blocklist term #{n}") for n in path_terms]
    if any(part.casefold() in PRIVATE_DIRS for part in pure.parts):
        violations.append(Violation(shown, "private directory"))
    if (name == ".env" or name.startswith(".env.")) and name not in SECRETS_ALLOWED:
        violations.append(Violation(shown, "secrets file"))
    if name.endswith(DATA_SUFFIXES):
        violations.append(Violation(shown, "database or data file"))
    if name.endswith(OPAQUE_SUFFIXES):
        violations.append(Violation(shown, "archive or office file"))
    return violations


def is_allowed_image(path: str) -> bool:
    pure = PurePosixPath(path)
    return (
        pure.name.casefold().endswith(IMAGE_SUFFIXES)
        and len(pure.parts) > 1
        and pure.parts[0] in IMAGE_DIRS
    )


def _decode_texts(content: bytes) -> list[str] | None:
    """Text views of content to scan for terms, or None if it is binary."""
    if content.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        return [content.decode("utf-32", errors="replace")]
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        return [content.decode("utf-16", errors="replace")]
    if b"\x00" in content[:BINARY_SNIFF_BYTES]:
        return None
    texts = [content.decode("utf-8", errors="ignore")]
    try:
        content.decode("utf-8")
    except UnicodeDecodeError:
        texts.append(content.decode("latin-1"))  # legacy 8-bit text: scan both readings
    return texts


def content_reasons(content: bytes, terms: Sequence[str], allow_image: bool = False) -> list[str]:
    """Why content is blocked. Depends only on the bytes and whether the path
    may hold a demo image, so callers can cache it per blob."""
    reasons = []
    if len(content) > MAX_FILE_BYTES:
        reasons.append(f"larger than {MAX_FILE_BYTES} bytes")

    texts = _decode_texts(content)
    if texts is None:
        if not allow_image:
            reasons.append("binary file")
            return reasons
        # A demo image in docs/ or examples/: pixels can't be scanned, but
        # embedded metadata can. Exact (case-insensitive) match only, since
        # separator-stripping random bytes would invent matches.
        raw = content.decode("latin-1").casefold()
        found = [n for n, t in enumerate(terms, start=1) if normalize(t) in raw]
    else:
        found = sorted({n for text in texts for n in _matching_terms(text, terms)})
    reasons.extend(f"contains blocklist term #{n}" for n in found)
    return reasons


def check_content(path: str, content: bytes, terms: Sequence[str]) -> list[Violation]:
    reasons = content_reasons(content, terms, is_allowed_image(path))
    if not reasons:
        return []
    shown = display_path(path, terms)
    return [Violation(shown, reason) for reason in reasons]


def display_ref(name: str, terms: Sequence[str] = ()) -> str:
    """The ref name as it may be printed: hashed if it contains a blocklist term."""
    return _redacted(name, terms, "ref") if _matching_terms(name, terms) else name


def check_ref(name: str, terms: Sequence[str]) -> list[Violation]:
    """Branch and tag names are pushed too, so they can leak a term."""
    shown = display_ref(name, terms)
    return [Violation(shown, f"ref name contains blocklist term #{n}") for n in _matching_terms(name, terms)]


def check_message(
    label: str, message: str, terms: Sequence[str], kind: str = "commit message"
) -> list[Violation]:
    """kind names what's checked in the reason, e.g. "commit message" or "tag message"."""
    return [Violation(label, f"{kind} contains blocklist term #{n}") for n in _matching_terms(message, terms)]


def check_files(files: dict[str, bytes], terms: Sequence[str]) -> list[Violation]:
    violations = []
    for path, content in files.items():
        violations.extend(check_path(path, terms))
        violations.extend(check_content(path, content, terms))
    return violations
