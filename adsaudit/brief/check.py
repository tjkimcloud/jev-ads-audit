"""check-brief: the guard for a written brief (every number and every cited id must come from brief-data).

`adsaudit check-brief FILE.md --data DATA.json` prints one line per violation and exits 0 when the
brief is clean, 4 when it has violations.

The brief is split into claim units: a paragraph, a list item (with its indented continuation
lines), a table row or a heading. Fenced code blocks are skipped. In each unit:

  - Citations are bracketed lists, e.g. [globex-leads.offer_type.demo, linkedin:123]. A token
    with '.', ':', '_' or a digit in it is a citation and must be a fact_id or the record_id of an
    example ad in the data. Plain words in brackets ([directional], [hypothesis]) are left alone,
    and so are markdown links.
  - Numbers must match a fact the unit cites (a number in a unit that cites no fact is a
    violation):
      "N of M", "N out of M", "N/M"  a fact with count N and n M
      "n=M"                         a fact with n M
      "X%" / "X percent"            a fact whose share is within half a point of X
      "Nx", "N times", "N:M"        the ratio of two cited facts' shares or counts (to one decimal)
      any other number              a fact's count or n
    Ignored: dates (YYYY-MM-DD), URLs, inline code, citations, and a list item's own number.
  - A quoted span ("..." or curly quotes) with a digit in it must appear in one of the example
    hooks (ad copy, compared case- and whitespace-insensitively); its numbers are the advertiser's,
    not facts.
  - A unit that cites or matches a fact with n below the directional threshold must contain the
    word "directional".
Spelled-out numbers ("three of ten") are not checked; the brief skill asks for digits.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from itertools import permutations
from pathlib import Path

from adsaudit.errors import UserError

EXIT_VIOLATIONS = 4
_FENCE = re.compile(r"^\s*(```|~~~)")
_LIST = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_LIST_NUMBER = re.compile(r"^(\s*)\d+[.)](\s+)")
_CITE = re.compile(r"\[([^\[\]\n]+)\](?!\()")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/\-]*$")
_LINK_TARGET = re.compile(r"\]\([^)\s]*\)")
_URL = re.compile(r"https?://\S+")
_CODE = re.compile(r"`[^`]*`")
_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?\b")
_QUOTE = re.compile(r"\"([^\"\n]+)\"|“([^”\n]+)”")
_SPACE = re.compile(r"\s+")
_INT = r"\d{1,3}(?:,\d{3})+|\d+"
_NUM = rf"(?:{_INT})(?:\.\d+)?"
_CLAIM = re.compile(
    rf"(?<![\w.])(?:"
    rf"(?P<of_a>{_INT})\s*(?:of|out\s+of|/)\s*(?P<of_b>{_INT})(?![\w.%])"
    rf"|\bn\s*=\s*(?P<n>{_INT})(?![\w.])"
    rf"|(?P<pct>{_NUM})\s*(?:%|percent\b)"
    rf"|(?P<ratio>{_NUM})\s*(?:x|×|times)(?!\w)"
    rf"|(?P<r_a>{_INT})\s*:\s*(?P<r_b>{_INT})(?![\w.])"
    rf"|(?P<bare>{_NUM})(?![\w%])"
    rf")",
    re.I,
)


@dataclass(frozen=True)
class Violation:
    line: int
    message: str

    def __str__(self) -> str:
        return f"line {self.line}: {self.message}"


@dataclass
class _Data:
    facts: dict[str, dict]
    ads: set[str]
    hooks: list[str]
    directional_below_n: int


def _norm(text: str) -> str:
    return _SPACE.sub(" ", text).strip().casefold()


def index_data(data: dict) -> _Data:
    facts: dict[str, dict] = {}
    ads: set[str] = set()
    hooks: list[str] = []

    def walk(node, under_examples=False):
        if isinstance(node, dict):
            if isinstance(node.get("fact_id"), str):
                facts[node["fact_id"]] = node
            if under_examples and isinstance(node.get("record_id"), str):
                ads.add(node["record_id"])
                hook = node.get("hook")
                if isinstance(hook, dict) and isinstance(hook.get("untrusted_text"), str):
                    hooks.append(_norm(hook["untrusted_text"]))
            for k, v in node.items():
                walk(v, under_examples or k == "examples")
        elif isinstance(node, list):
            for v in node:
                walk(v, under_examples)

    walk(data)
    threshold = (data.get("sample_flags") or {}).get("directional_below_n", 5) if isinstance(data, dict) else 5
    return _Data(facts, ads, hooks, int(threshold))


def load_data(path: Path) -> _Data:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise UserError(f"data file {path} not found; run `adsaudit -w WS brief-data --out {path}` first") from None
    except (ValueError, UnicodeDecodeError):
        raise UserError(f"data file {path} is not brief-data JSON") from None
    if not isinstance(data, dict):
        raise UserError(f"data file {path} is not brief-data JSON")
    return index_data(data)


def _units(text: str) -> list[list[tuple[int, str]]]:
    """Claim units of a markdown document as lists of (line number, line)."""
    units: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] | None = None
    kind = None
    fenced = False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE.match(line):
            fenced = not fenced
            current = None
            continue
        if fenced:
            continue
        if not line.strip():
            current = None
            continue
        stripped = line.lstrip()
        if stripped.startswith("#") or stripped.startswith("|"):
            units.append([(number, line)])
            current = None
            continue
        if _LIST.match(line):
            current, kind = [(number, line)], "list"
            units.append(current)
            continue
        if current is not None and (kind == "para" or line[:1].isspace()):
            current.append((number, line))
            continue
        current, kind = [(number, line)], "para"
        units.append(current)
    return units


def _citations(line: str) -> tuple[list[str], str]:
    """Citation tokens on a line and the line with every citation blanked out."""
    tokens: list[str] = []

    def take(m: re.Match) -> str:
        parts = [p for p in re.split(r"[,;\s]+", m.group(1).strip()) if p]
        if not parts or not all(_TOKEN.match(p) for p in parts):
            return m.group(0)  # not a citation list: ordinary bracketed text
        ids = [p.rstrip(".") for p in parts if re.search(r"[.:_\d]", p.rstrip("."))]
        if not ids:
            return m.group(0)
        tokens.extend(ids)
        return " " * len(m.group(0))

    return tokens, _CITE.sub(take, line)


def _int(text: str) -> int:
    return int(text.replace(",", ""))


def _matches(kind: str, m: re.Match, facts: list[dict]) -> list[dict]:
    if kind == "of":
        a, b = _int(m["of_a"]), _int(m["of_b"])
        return [f for f in facts if f.get("count") == a and f.get("n") == b]
    if kind == "n":
        b = _int(m["n"])
        return [f for f in facts if f.get("n") == b]
    if kind == "pct":
        x = float(m["pct"].replace(",", ""))
        return [f for f in facts if isinstance(f.get("share"), (int, float))
                and abs(x - f["share"] * 100) <= 0.5 + 1e-6]
    if kind in ("ratio", "r"):
        r = float(m["ratio"].replace(",", "")) if kind == "ratio" else _int(m["r_a"]) / max(_int(m["r_b"]), 1)
        hits = []
        for f, g in permutations(facts, 2):
            for key in ("share", "count"):
                a, b = f.get(key), g.get(key)
                if isinstance(a, (int, float)) and isinstance(b, (int, float)) and b:
                    q = a / b
                    if round(q, 1) == round(r, 1) or (float(r).is_integer() and round(q) == r):
                        hits += [f, g]
        return hits
    x = m["bare"]
    if "." in x:
        return []
    k = _int(x)
    return [f for f in facts if f.get("count") == k or f.get("n") == k]


def _kind(m: re.Match) -> str:
    for kind, group in (("of", "of_a"), ("n", "n"), ("pct", "pct"), ("ratio", "ratio"), ("r", "r_a")):
        if m[group] is not None:
            return kind
    return "bare"


def check_text(text: str, data: dict | _Data) -> list[Violation]:
    d = data if isinstance(data, _Data) else index_data(data)
    out: list[Violation] = []
    for unit in _units(text):
        unit_text = " ".join(line for _, line in unit)
        cited: dict[str, tuple[dict, int]] = {}
        scrubbed: list[tuple[int, str]] = []
        for number, line in unit:
            tokens, rest = _citations(line)
            for t in tokens:
                if t in d.facts:
                    cited.setdefault(t, (d.facts[t], number))
                elif t not in d.ads:
                    out.append(Violation(number, f"cites {t!r}, which is not a fact_id or example ad id in the data"))
            rest = _LINK_TARGET.sub("]", rest)
            rest = _URL.sub(" ", rest)
            rest = _CODE.sub(" ", rest)
            rest = _DATE.sub(" ", rest)
            rest = _LIST_NUMBER.sub(r"\1\2", rest) if number == unit[0][0] else rest

            def quote(m: re.Match, number=number) -> str:
                span = m.group(1) or m.group(2)
                if re.search(r"\d", span) and not any(_norm(span) in h for h in d.hooks):
                    out.append(Violation(number, f"quoted text {span!r} has numbers but is not in any example hook"))
                return " " * len(m.group(0))

            scrubbed.append((number, _QUOTE.sub(quote, rest)))

        candidates = [f for f, _ in cited.values()]
        used: dict[str, tuple[dict, int]] = dict(cited)
        for number, line in scrubbed:
            for m in _CLAIM.finditer(line):
                claim = m.group(0).strip()
                if not candidates:
                    out.append(Violation(number, f"{claim!r} cites no fact_id; cite the fact it comes from"))
                    continue
                hits = _matches(_kind(m), m, candidates)
                if not hits:
                    ids = ", ".join(cited)
                    out.append(Violation(number, f"{claim!r} matches none of the cited facts ({ids})"))
                for f in hits:
                    used.setdefault(f["fact_id"], (f, number))
        if "directional" not in unit_text.casefold():
            for fid, (f, number) in used.items():
                n = f.get("n")
                if isinstance(n, int) and n < d.directional_below_n:
                    out.append(Violation(number, f"{fid} has n={n} (below {d.directional_below_n}): "
                                                 "say 'directional' in this claim"))
    return sorted(out, key=lambda v: v.line)


def check_file(brief: Path, data_path: Path) -> list[Violation]:
    data = load_data(data_path)
    try:
        text = brief.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise UserError(f"brief {brief} not found") from None
    except UnicodeDecodeError:
        raise UserError(f"brief {brief} must be UTF-8") from None
    return check_text(text, data)
