#!/usr/bin/env python3
"""Run the private-data guard.

  --staged  check what's staged for commit (used by the pre-commit hook)
  --all     check every tracked file (used by CI)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adsaudit.ops.guard import DEFAULT_BLOCKLIST, check_files, load_blocklist  # noqa: E402


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def staged_files() -> dict[str, bytes]:
    names = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR").decode().splitlines()
    return {name: _git("show", f":{name}") for name in names}


def tracked_files() -> dict[str, bytes]:
    names = _git("ls-files").decode().splitlines()
    return {name: Path(name).read_bytes() for name in names if Path(name).is_file()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)

    terms = load_blocklist()
    if not terms:
        if os.environ.get("ADSAUDIT_REQUIRE_BLOCKLIST") == "1":
            print("Private-data guard: blocklist required but missing or empty.", file=sys.stderr)
            return 1
        print(
            f"warning: no blocklist (set ADSAUDIT_BLOCKLIST or create {DEFAULT_BLOCKLIST}); "
            "checking paths and sizes only",
            file=sys.stderr,
        )

    files = staged_files() if args.staged else tracked_files()
    violations = check_files(files, terms)
    for v in violations:
        print(f"BLOCKED {v.path}: {v.reason}")
    if violations:
        print(f"\nPrivate-data guard failed: {len(violations)} problem(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
