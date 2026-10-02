"""Private-data guard: keeps workspace data out of the public repo.

Blocks three things in anything about to be committed:
  1. paths that only ever hold private data (workspaces/, private/, .env, databases)
  2. files too large to be source code
  3. any term from a blocklist stored OUTSIDE the repo. The blocklist names the
     private brands, so it can't live in the repo itself. Violations report the
     term's line number, never the term, so CI logs don't leak it either.

Standard library only: this runs inside a bare git hook.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BLOCKED_PREFIXES = ("workspaces/", "private/")
BLOCKED_NAMES = (".env",)
BLOCKED_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".parquet")
MAX_FILE_BYTES = 1_000_000
DEFAULT_BLOCKLIST = Path.home() / ".config" / "adsaudit" / "blocklist.txt"


@dataclass(frozen=True)
class Violation:
    path: str
    reason: str


def load_blocklist(path: Path | None = None) -> list[str]:
    path = path or Path(os.environ.get("ADSAUDIT_BLOCKLIST", DEFAULT_BLOCKLIST))
    if not path.exists():
        return []
    terms = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            terms.append(line)
    return terms


def check_path(path: str) -> list[Violation]:
    name = PurePosixPath(path).name
    violations = []
    if path.startswith(BLOCKED_PREFIXES):
        violations.append(Violation(path, "private directory"))
    if name in BLOCKED_NAMES:
        violations.append(Violation(path, "secrets file"))
    if name.endswith(BLOCKED_SUFFIXES):
        violations.append(Violation(path, "database or data file"))
    return violations


def check_content(path: str, content: bytes, terms: list[str]) -> list[Violation]:
    violations = []
    if len(content) > MAX_FILE_BYTES:
        violations.append(Violation(path, f"larger than {MAX_FILE_BYTES} bytes"))
    text = content.decode("utf-8", errors="ignore").lower()
    for number, term in enumerate(terms, start=1):
        if term.lower() in text:
            violations.append(Violation(path, f"contains blocklist term #{number}"))
    return violations


def check_files(files: dict[str, bytes], terms: list[str]) -> list[Violation]:
    violations = []
    for path, content in files.items():
        violations.extend(check_path(path))
        violations.extend(check_content(path, content, terms))
    return violations
