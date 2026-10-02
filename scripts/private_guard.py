#!/usr/bin/env python3
"""Run the private-data guard.

  --staged        check what's staged for commit (pre-commit hook)
  --all           check every file in the index (CI)
  --history       check every file version and commit message reachable from
                  any ref (pre-push hook, CI)
  --message FILE  check a commit message file (commit-msg hook)
  --refs-from-stdin
                  check the local and remote ref names git hands the pre-push
                  hook on stdin ("<local ref> <local sha> <remote ref> <remote sha>")

File contents always come from git objects (the index or a commit), never the
working tree, so what's checked is exactly what would be committed or pushed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adsaudit.ops.guard import (  # noqa: E402
    DEFAULT_BLOCKLIST,
    BlocklistError,
    Violation,
    check_content,
    check_message,
    check_path,
    check_ref,
    display_path,
    display_ref,
    load_blocklist,
)

SCISSORS = "# ------------------------ >8 ------------------------"


def _git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


def _split_z(raw: bytes) -> list[str]:
    return [os.fsdecode(part) for part in raw.split(b"\0") if part]


def _read_blob(spec: str) -> bytes | None:
    """Contents of a blob (e.g. ':path' or '<sha>'), or None if it isn't a readable blob."""
    try:
        return _git("cat-file", "blob", spec)
    except subprocess.CalledProcessError:
        return None


def _check_entry(path: str, content: bytes | None, terms: list[str]) -> list[Violation]:
    violations = check_path(path, terms)
    if content is None:
        violations.append(Violation(display_path(path, terms), "unreadable entry"))
    else:
        violations.extend(check_content(path, content, terms))
    return violations


def _check_index_paths(names: list[str], terms: list[str]) -> list[Violation]:
    violations = []
    for name in dict.fromkeys(names):  # unmerged paths are listed once per stage
        violations.extend(_check_entry(name, _read_blob(f":{name}"), terms))
    return violations


def check_staged(terms: list[str]) -> list[Violation]:
    names = _split_z(_git("diff", "--cached", "--name-only", "-z", "--diff-filter=d"))
    return _check_index_paths(names, terms)


def check_all(terms: list[str]) -> list[Violation]:
    return _check_index_paths(_split_z(_git("ls-files", "-z")), terms)


def _changed_entries(sha: str) -> list[tuple[str, str]]:
    """(path, blob sha) for every non-deleted path a commit changes.

    `-m` diffs a merge against each parent, so content introduced by the merge
    itself (conflict resolutions, evil merges) isn't missed.
    """
    raw = _git("diff-tree", "-r", "-z", "-m", "--no-commit-id", "--no-renames",
               "--diff-filter=d", "--root", sha)
    parts = raw.split(b"\0")
    entries = []
    for i in range(0, len(parts) - 1, 2):
        meta, path = parts[i].decode(), os.fsdecode(parts[i + 1])
        if not meta.startswith(":"):
            continue
        entries.append((path, meta.split()[3]))
    return entries


def check_history(terms: list[str]) -> list[Violation]:
    violations: list[Violation] = []
    shas = _git("rev-list", "--all").decode().split()
    seen: set[tuple[str, str]] = set()
    blobs: dict[str, bytes | None] = {}
    for sha in shas:
        for path, blob in _changed_entries(sha):
            if (path, blob) in seen:
                continue
            seen.add((path, blob))
            if blob not in blobs:
                blobs[blob] = _read_blob(blob)
            for v in _check_entry(path, blobs[blob], terms):
                violations.append(Violation(f"{v.path} (commit {sha[:10]})", v.reason))

    if shas:
        log = _git("log", "--all", "--format=%H%x00%B%x00").split(b"\0")
        for i in range(0, len(log) - 1, 2):
            sha = log[i].decode().strip()
            message = log[i + 1].decode("utf-8", errors="replace")
            violations.extend(check_message(f"commit {sha[:10]}", message, terms))

    violations.extend(check_ref_names(terms))
    violations.extend(check_tag_messages(terms))
    return violations


def _for_each_ref(fmt: str, *patterns: str) -> list[str]:
    # git forbids control characters and spaces in ref names, so one line per ref is safe.
    raw = _git("for-each-ref", f"--format={fmt}", *patterns)
    return [os.fsdecode(line) for line in raw.splitlines() if line.strip()]


def _ref_names() -> list[str]:
    return _for_each_ref("%(refname)")


def check_ref_names(terms: list[str]) -> list[Violation]:
    """Every local branch, tag and other ref name."""
    return [v for name in _ref_names() for v in check_ref(name, terms)]


def _tag_message(raw: bytes) -> str:
    """The message of a raw tag object: everything after the header's blank line."""
    _, _, message = raw.partition(b"\n\n")
    return message.decode("utf-8", errors="replace")


def check_tag_messages(terms: list[str]) -> list[Violation]:
    """Annotated tag messages, following tags that point at other tags."""
    violations = []
    seen: set[str] = set()
    for entry in _for_each_ref("%(objecttype) %(objectname) %(refname)", "refs/tags"):
        objtype, sha, ref = entry.split(" ", 2)
        label = f"tag {display_ref(ref, terms)}"
        while objtype == "tag" and sha not in seen:
            seen.add(sha)
            body = _git("cat-file", "tag", sha)
            violations.extend(check_message(label, _tag_message(body), terms, kind="tag message"))
            header = body.partition(b"\n\n")[0].decode("utf-8", errors="replace").splitlines()
            fields = dict(line.split(" ", 1) for line in header if " " in line)
            objtype, sha = fields.get("type", ""), fields.get("object", "")
    return violations


def check_refs_from_stdin(terms: list[str]) -> list[Violation]:
    """Ref names from pre-push stdin: both the local ref and the remote ref it updates."""
    violations = []
    for line in sys.stdin.buffer.read().splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        for name in (os.fsdecode(fields[0]), os.fsdecode(fields[2])):
            if name != "(delete)":
                violations.extend(check_ref(name, terms))
    return violations


def check_message_file(path: str, terms: list[str]) -> list[Violation]:
    text = Path(path).read_bytes().decode("utf-8", errors="replace")
    lines = []
    for line in text.splitlines():
        if line == SCISSORS:  # `git commit -v`: everything below is the diff, not the message
            break
        if not line.startswith("#"):
            lines.append(line)
    return check_message("commit message", "\n".join(lines), terms)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--history", action="store_true")
    mode.add_argument("--message", metavar="FILE")
    mode.add_argument("--refs-from-stdin", action="store_true")
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(errors="backslashreplace")  # undecodable path bytes must not crash output

    try:
        terms = load_blocklist()
    except BlocklistError as exc:
        print(f"Private-data guard: {exc}", file=sys.stderr)
        return 1
    if not terms:
        if os.environ.get("ADSAUDIT_REQUIRE_BLOCKLIST") == "1":
            print("Private-data guard: blocklist required but missing or empty.", file=sys.stderr)
            return 1
        print(
            f"warning: no blocklist (set ADSAUDIT_BLOCKLIST or create {DEFAULT_BLOCKLIST}); "
            "checking paths, file types and sizes only",
            file=sys.stderr,
        )

    if args.staged:
        violations = check_staged(terms)
    elif args.all:
        violations = check_all(terms)
    elif args.history:
        violations = check_history(terms)
    elif args.refs_from_stdin:
        violations = check_refs_from_stdin(terms)
    else:
        violations = check_message_file(args.message, terms)

    for v in violations:
        print(f"BLOCKED {v.path}: {v.reason}")
    if violations:
        print(f"\nPrivate-data guard failed: {len(violations)} problem(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
