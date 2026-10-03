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
a NUL byte that `git log` would cut off. Only the expected headers, in their
expected order, are skipped: a commit's leading `tree <id>`, the `parent <id>`
lines right after it, then the first `author` and `committer`; a tag's leading
`object <id>`, `type`, `tag` (checked as a ref name instead) and `tagger`.
Author, committer and tagger are people, not client brands, and would mostly be
false positives. Any duplicate or out-of-place header line is scanned.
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
ID_LINE_RE = re.compile(rb"([a-z]+) ([0-9a-f]{40}(?:[0-9a-f]{24})?)")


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


def _id_line(line: bytes, key: bytes) -> str | None:
    """The object id if line is exactly `<key> <40 or 64 hex>`, else None."""
    match = ID_LINE_RE.fullmatch(line)
    return match.group(2).decode() if match and match.group(1) == key else None


def _scan_text(lines: list[bytes], message: bytes) -> str:
    """Remaining header lines plus the message, as text to scan. Bytes that
    aren't UTF-8 are also read as Latin-1, since the object may declare
    another encoding."""
    body = b"\n".join(lines) + b"\n\n" + message
    texts = [body.decode("utf-8", "ignore")]
    try:
        body.decode("utf-8")
    except UnicodeDecodeError:
        texts.append(body.decode("latin-1"))
    return "\n".join(texts)


def _commit_text(raw: bytes) -> str:
    """A raw commit minus its expected leading headers (see module docstring)."""
    header, _, message = raw.partition(b"\n\n")
    lines = header.split(b"\n")
    i = 0
    if i < len(lines) and _id_line(lines[i], b"tree"):
        i += 1
        while i < len(lines) and _id_line(lines[i], b"parent"):
            i += 1
    if i < len(lines) and lines[i].startswith(b"author "):
        i += 1
    if i < len(lines) and lines[i].startswith(b"committer "):
        i += 1
    return _scan_text(lines[i:], message)


def _parse_tag(raw: bytes) -> tuple[str | None, str | None, str]:
    """(target id, tag name, text to scan) of a raw tag object."""
    header, _, message = raw.partition(b"\n\n")
    lines = header.split(b"\n")
    target = name = None
    i = 0
    if i < len(lines):
        target = _id_line(lines[i], b"object")
        if target:
            i += 1
    if i < len(lines) and lines[i].startswith(b"type "):
        i += 1
    if i < len(lines) and lines[i].startswith(b"tag "):
        name = os.fsdecode(lines[i][4:])
        i += 1
    if i < len(lines) and lines[i].startswith(b"tagger "):
        i += 1
    return target, name, _scan_text(lines[i:], message)


def _check_commit_objects(scanner: Scanner, revs: list[str]) -> list[Violation]:
    violations = []
    for sha in _git("rev-list", *revs).decode().split():
        obj = scanner.reader.read(sha)
        label = f"commit {sha[:10]}"
        if obj is None or obj[0] != "commit":
            violations.append(Violation(label, "unreadable entry"))
            continue
        violations.extend(check_message(label, _commit_text(obj[1]), scanner.terms))
    return violations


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
            target, name, text = _parse_tag(data)
            if name is not None:
                violations.extend(check_ref(name, terms))
            violations.extend(check_message(label, text, terms, kind="tag message"))
            if target is None:
                violations.append(Violation(label, "unreadable entry"))  # can't follow it
                break
            sha = target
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


def check_history(
    scanner: Scanner, pushed: list[str] = (), exempt_ref_names: frozenset[str] = frozenset()
) -> list[Violation]:
    """exempt_ref_names: local refs whose *names* aren't checked (what they
    point at still is). Used for tracking refs of remote branches being deleted."""
    terms = scanner.terms
    violations: list[Violation] = []
    seen: set[str] = set()

    for line in _git("for-each-ref", "--format=%(objectname) %(refname)").splitlines():
        sha, _, ref = os.fsdecode(line).partition(" ")
        if ref == "refs/stash":
            continue
        if ref not in exempt_ref_names:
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


def check_pre_push(scanner: Scanner, stdin: bytes, remote: str | None = None) -> list[Violation]:
    """remote: the remote's name (the pre-push hook's $1), so deleting
    `refs/heads/<b>` there also excuses the name of `refs/remotes/<remote>/<b>`."""
    violations = []
    pushed = []
    exempt = set()
    for line in stdin.splitlines():
        fields = line.split()
        if len(fields) != 4:
            continue
        local_ref, local_sha, remote_ref = (os.fsdecode(f) for f in fields[:3])
        if ZERO_RE.fullmatch(local_sha):
            # A deletion pushes no objects and no new name: removing a remote
            # ref whose name leaks a term is exactly what should be allowed,
            # along with its local tracking ref, which git removes afterwards.
            if remote and remote_ref.startswith("refs/heads/"):
                exempt.add(f"refs/remotes/{remote}/{remote_ref[len('refs/heads/'):]}")
            continue
        violations.extend(check_ref(local_ref, scanner.terms))
        violations.extend(check_ref(remote_ref, scanner.terms))
        if SHA_RE.fullmatch(local_sha):
            pushed.append(local_sha)
        else:
            violations.append(Violation("pushed object", "unreadable entry"))
    violations.extend(check_history(scanner, list(dict.fromkeys(pushed)), frozenset(exempt)))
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
    crafted path or ref can't forge or disguise output lines. Backslashes are
    escaped too, so a literal "\\n" in a name can't pass for an escaped newline."""
    return "".join(
        ch.encode("unicode_escape").decode("ascii")
        if ch == "\\" or unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp") else ch
        for ch in text
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true")
    mode.add_argument("--all", action="store_true")
    mode.add_argument("--history", action="store_true")
    mode.add_argument("--pre-push", action="store_true")
    parser.add_argument("--remote", metavar="NAME", help="with --pre-push: the remote being pushed to")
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
        try:
            with ObjectReader() as reader:
                scanner = Scanner(terms, reader)
                if args.staged:
                    violations = check_staged(scanner)
                elif args.all:
                    violations = check_all(scanner)
                elif args.history:
                    violations = check_history(scanner)
                else:
                    violations = check_pre_push(scanner, stdin, args.remote)
        except subprocess.CalledProcessError as exc:
            # Fail closed, without echoing git's stderr (it can quote paths).
            args_ = list(exc.cmd[1:])
            while args_ and args_[0].startswith("-"):
                args_ = args_[2:] if args_[0] == "-c" else args_[1:]
            subcommand = args_[0] if args_ else "?"
            print(f"Private-data guard: `git {subcommand}` failed (exit {exc.returncode}); "
                  "refusing to continue.", file=sys.stderr)
            return 1

    for v in violations:
        print(f"BLOCKED {_printable(v.path)}: {v.reason}")
    if violations:
        print(f"\nPrivate-data guard failed: {len(violations)} problem(s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
