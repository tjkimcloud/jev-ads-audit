#!/usr/bin/env python3
"""Run the private-data guard.

  --staged        check what's staged for commit (pre-commit hook)
  --all           check every file in the index (CI)
  --history       check every file version, commit and tag message, ref name
                  and tagged object reachable from any ref except refs/stash
                  (CI)
  --pre-push      what the pre-push hook needs: reads git's
                  "<local ref> <local sha> <remote ref> <remote sha>" lines on
                  stdin, checks both ref names, and runs the --history scan
                  with every pushed sha added, so a commit reachable only from
                  the reflog (after a reset or amend) can't be pushed unscanned
  --message FILE  check a commit message file (commit-msg hook)

File contents always come from git objects (the index or a commit), never the
working tree, so what's checked is exactly what would be committed or pushed.
Every object is read through one `git cat-file --batch` process, and history
is listed with a single `git log`, so a full scan stays fast.

Commits and annotated tags are scanned as raw objects: the message plus every
header (encoding, mergetag, signatures, anything unusual), including text after
a NUL byte that `git log` would cut off. Author, committer and tagger lines are
skipped: they're people, not client brands, and would mostly be false positives.
Tree, parent, object and type lines are only object ids.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from adsaudit.ops.guard import (  # noqa: E402
    DEFAULT_BLOCKLIST,
    BlocklistError,
    Violation,
    check_message,
    check_path,
    check_ref,
    content_reasons,
    display_path,
    display_ref,
    is_allowed_image,
    load_blocklist,
)

SCISSORS = "# ------------------------ >8 ------------------------"
SHA_RE = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")  # SHA-1 or SHA-256
ZERO_RE = re.compile(r"0+")
# What --history covers. The stash is local scratch space and is never pushed.
HISTORY_REVS = ("--exclude=refs/stash", "--all")
# Raw object header lines that aren't scanned (see the module docstring). A tag's
# own `tag <name>` line is checked as a ref name instead.
COMMIT_SKIP_HEADERS = {b"tree", b"parent", b"author", b"committer"}
TAG_SKIP_HEADERS = {b"object", b"type", b"tagger", b"tag"}


def _git(*args: str) -> bytes:
    # --no-replace-objects: `git replace` must not be able to hide history from the scan.
    return subprocess.run(["git", "--no-replace-objects", *args], check=True, capture_output=True).stdout


class ObjectReader:
    """One persistent `git cat-file --batch` process for every object read."""

    def __init__(self) -> None:
        self._proc = subprocess.Popen(
            ["git", "--no-replace-objects", "cat-file", "--batch"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )

    def read(self, spec: str) -> tuple[str, bytes] | None:
        """(type, contents) of an object, or None if it doesn't exist."""
        if "\n" in spec:
            return None
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(spec.encode("utf-8", "surrogateescape") + b"\n")
        self._proc.stdin.flush()
        header = self._proc.stdout.readline().split()
        if len(header) != 3:  # "<spec> missing" or "<spec> ambiguous"
            return None
        data = self._proc.stdout.read(int(header[2]))
        self._proc.stdout.read(1)  # trailing newline
        return header[1].decode(), data

    def blob(self, spec: str) -> bytes | None:
        obj = self.read(spec)
        return obj[1] if obj is not None and obj[0] == "blob" else None

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        self._proc.wait()

    def __enter__(self) -> ObjectReader:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class Scanner:
    """Applies the guard rules, caching by path and by blob."""

    def __init__(self, terms: list[str], reader: ObjectReader) -> None:
        self.terms = terms
        self.reader = reader
        self._paths: dict[str, list[Violation]] = {}
        self._contents: dict[tuple[str, bool], list[str] | None] = {}

    def _content(self, blob: str, allow_image: bool) -> list[str] | None:
        key = (blob, allow_image)
        if key not in self._contents:
            data = self.reader.blob(blob)
            self._contents[key] = None if data is None else content_reasons(data, self.terms, allow_image)
        return self._contents[key]

    def entry(self, path: str, blob: str, where: str = "") -> list[Violation]:
        """A file at `path` whose contents are object `blob`."""
        if path not in self._paths:
            self._paths[path] = check_path(path, self.terms)
        violations = list(self._paths[path])
        reasons = self._content(blob, is_allowed_image(path))
        if reasons is None:
            reasons = ["unreadable entry"]
        if reasons:
            shown = display_path(path, self.terms)
            violations.extend(Violation(shown, reason) for reason in reasons)
        if where:
            violations = [Violation(f"{v.path} ({where})", v.reason) for v in violations]
        return violations

    def entries(self, items: list[tuple[str, str]]) -> list[Violation]:
        return [v for path, blob in dict.fromkeys(items) for v in self.entry(path, blob)]


def _raw_pairs(raw: bytes) -> list[tuple[str, str, str]]:
    """(status, dst sha, path) from `--raw -z` diff output."""
    tokens = raw.split(b"\0")
    out = []
    i = 0
    while i + 1 < len(tokens):
        meta = tokens[i].lstrip(b"\n")
        if meta.startswith(b":"):
            fields = meta.decode().split()
            out.append((fields[4], fields[3], os.fsdecode(tokens[i + 1])))
            i += 2
        else:
            i += 1
    return out


def check_staged(scanner: Scanner) -> list[Violation]:
    raw = _git("diff", "--cached", "--raw", "-z", "--no-renames", "--no-abbrev", "--diff-filter=d")
    # An unmerged path has an all-zero sha here, which reads as "unreadable entry".
    return scanner.entries([(path, sha) for _, sha, path in _raw_pairs(raw)])


def check_all(scanner: Scanner) -> list[Violation]:
    items = []
    for record in _git("ls-files", "-s", "-z").split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            items.append((os.fsdecode(path), meta.split()[1].decode()))
    return scanner.entries(items)


def _history_files(revs: list[str]) -> list[tuple[str, str, str]]:
    """(commit, path, blob) for every non-deleted path each commit changes.

    `--diff-merges=separate` diffs a merge against each parent, so content the
    merge itself introduces (conflict resolutions, evil merges) isn't missed.
    """
    raw = _git("-c", "log.showRoot=true", "log", *revs, "--diff-merges=separate", "--raw", "-z",
               "--no-renames", "--no-abbrev", "--no-color", "--format=%x01%H")
    tokens = raw.split(b"\0")
    out = []
    commit = ""
    i = 0
    while i < len(tokens):
        token = tokens[i].lstrip(b"\n")
        if token.startswith(b"\x01"):
            commit = token[1:].decode()
            i += 1
        elif token.startswith(b":") and i + 1 < len(tokens):
            fields = token.decode().split()
            if not fields[4].startswith("D"):
                out.append((commit, os.fsdecode(tokens[i + 1]), fields[3]))
            i += 2  # the path token is consumed even if it looks like a header
        else:
            i += 1
    return out


def _object_text(raw: bytes, skip: set[bytes]) -> str:
    """A raw commit/tag object minus the skipped header lines, as text to scan.

    Continuation lines (a multi-line header such as gpgsig or mergetag) start
    with a space, so they're kept. Bytes that aren't UTF-8 are also read as
    Latin-1, since the object may declare another encoding.
    """
    header, _, message = raw.partition(b"\n\n")
    kept = [line for line in header.split(b"\n") if line.split(b" ", 1)[0] not in skip]
    body = b"\n".join(kept) + b"\n\n" + message
    texts = [body.decode("utf-8", "ignore")]
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        texts.append(body.decode("latin-1"))
    return "\n".join(texts)


def _check_commit_objects(scanner: Scanner, revs: list[str]) -> list[Violation]:
    violations = []
    for sha in _git("rev-list", *revs).decode().split():
        obj = scanner.reader.read(sha)
        label = f"commit {sha[:10]}"
        if obj is None or obj[0] != "commit":
            violations.append(Violation(label, "unreadable entry"))
            continue
        violations.extend(check_message(label, _object_text(obj[1], COMMIT_SKIP_HEADERS), scanner.terms))
    return violations


def _tag_fields(data: bytes) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in data.partition(b"\n\n")[0].decode("utf-8", "replace").splitlines():
        key, _, value = line.partition(" ")
        fields.setdefault(key, value)
    return fields


def _check_ref_target(scanner: Scanner, sha: str, label: str, seen: set[str]) -> list[Violation]:
    """Follow a ref's object through any annotated tags to what it finally names.

    Commits are covered by the history scan; this catches what it can't see:
    tag messages, the `tag <name>` header inside a tag object, and tags that
    point straight at a blob or tree.
    """
    terms = scanner.terms
    violations = []
    while sha not in seen:
        seen.add(sha)
        obj = scanner.reader.read(sha)
        if obj is None:
            violations.append(Violation(label, "unreadable entry"))
            break
        kind, data = obj
        if kind == "tag":
            fields = _tag_fields(data)
            violations.extend(check_ref(fields.get("tag", ""), terms))
            violations.extend(check_message(label, _object_text(data, TAG_SKIP_HEADERS), terms,
                                            kind="tag message"))
            sha = fields.get("object", "")
        elif kind == "blob":
            violations.extend(Violation(label, r) for r in content_reasons(data, terms))
            break
        elif kind == "tree":
            for record in _git("ls-tree", "-r", "-z", "--full-tree", sha).split(b"\0"):
                if record:
                    meta, _, path = record.partition(b"\t")
                    violations.extend(scanner.entry(os.fsdecode(path), meta.split()[2].decode(), where=label))
            break
        else:  # commit
            break
    return violations


def check_history(scanner: Scanner, pushed: list[str] = ()) -> list[Violation]:
    terms = scanner.terms
    violations: list[Violation] = []
    seen: set[str] = set()

    for line in _git("for-each-ref", "--format=%(objectname) %(refname)").splitlines():
        sha, _, ref = os.fsdecode(line).partition(" ")
        if ref == "refs/stash":
            continue
        violations.extend(check_ref(ref, terms))
        violations.extend(_check_ref_target(scanner, sha, display_ref(ref, terms), seen))

    extra = []
    for sha in pushed:
        if scanner.reader.read(sha) is None:
            violations.append(Violation(f"pushed object {sha[:10]}", "unreadable entry"))
            continue
        extra.append(sha)
        violations.extend(_check_ref_target(scanner, sha, f"pushed object {sha[:10]}", seen))

    revs = [*HISTORY_REVS, *extra]
    if not _git("rev-list", "-n", "1", *revs).strip():
        return violations  # no commits at all

    done: set[tuple[str, str]] = set()
    for commit, path, blob in _history_files(revs):
        if (path, blob) not in done:
            done.add((path, blob))
            violations.extend(scanner.entry(path, blob, where=f"commit {commit[:10]}"))
    violations.extend(_check_commit_objects(scanner, revs))
    return violations


def check_pre_push(scanner: Scanner, stdin: bytes) -> list[Violation]:
    violations = []
    pushed = []
    for line in stdin.splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        local_ref, local_sha, remote_ref = (os.fsdecode(f) for f in fields[:3])
        if ZERO_RE.fullmatch(local_sha):
            # A deletion pushes no objects and no new name: removing a remote
            # ref whose name leaks a term is exactly what should be allowed.
            continue
        violations.extend(check_ref(local_ref, scanner.terms))
        violations.extend(check_ref(remote_ref, scanner.terms))
        if SHA_RE.fullmatch(local_sha):
            pushed.append(local_sha)
        else:
            violations.append(Violation("pushed object", "unreadable entry"))
    violations.extend(check_history(scanner, list(dict.fromkeys(pushed))))
    return violations


def check_message_file(path: str, terms: list[str]) -> list[Violation]:
    # Comment lines are scanned too (fail closed): only the scissors line of
    # `git commit -v` ends the message, since the diff below it isn't the message.
    text = Path(path).read_bytes().decode("utf-8", errors="replace")
    lines = []
    for line in text.splitlines():
        if line == SCISSORS:
            break
        lines.append(line)
    return check_message("commit message", "\n".join(lines), terms)


def _printable(text: str) -> str:
    """Escape control and format characters (newlines, bidi overrides) so a
    crafted path or ref can't forge or disguise output lines."""
    return "".join(
        ch.encode("unicode_escape").decode("ascii")
        if unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
        for ch in text
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--history", action="store_true")
    mode.add_argument("--pre-push", action="store_true")
    mode.add_argument("--message", metavar="FILE")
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

    if args.message:
        violations = check_message_file(args.message, terms)
    else:
        stdin = sys.stdin.buffer.read() if args.pre_push else b""
        with ObjectReader() as reader:
            scanner = Scanner(terms, reader)
            if args.staged:
                violations = check_staged(scanner)
            elif args.all:
                violations = check_all(scanner)
            elif args.history:
                violations = check_history(scanner)
            else:
                violations = check_pre_push(scanner, stdin)

    for v in violations:
        print(f"BLOCKED {_printable(v.path)}: {v.reason}")
    if violations:
        print(f"\nPrivate-data guard failed: {len(violations)} problem(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
