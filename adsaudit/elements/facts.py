"""Code facts about element text: computed here, stored under the payload's `facts`, never asked of Jev.

- `extract_stats`: percentages, ranges, money amounts, "N+" counts and "Nx" multiples. Matching
  runs on an NFKC copy of the text (so full-width "９８％" is found), and each stat is reported
  as written in the ad.
- `find_competitors`: dictionary match against workspace brand names, case-insensitive (NFKC,
  casefold) and word-bounded ("Globexian" does not match "Globex"). The longest name wins
  where names overlap.
- `contains_number`: a digit run not glued to letters and not an acronym's designator.
- `reading_ease`: Flesch reading ease (206.835 - 1.015 words/sentence - 84.6 syllables/word)
  with a vowel-group syllable count. Rough, English-only, no dependency; None under 8 words.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from adsaudit.elements.text import split_sentences

_NUM = r"(?:\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_CUR = r"[$€£¥]"
_CODE = r"(?:USD|EUR|GBP|CAD|AUD|INR|JPY|CHF)"
_SCALE = r"(?:[kKmMbB](?![A-Za-z]))"
_MULT = r"\s?[xX×](?![A-Za-z0-9])"
_SIGN = r"[+\-−]"
# Not glued to a word, a decimal, a currency sign or a hyphen (so phone-number pieces never start a stat).
_START = r"(?<![\w.,$€£¥\-−+])"
_PHONE = r"(?!(?:1[-.\s])?(?:\d{3}[-.\s])?\d{3}[-.]\d{4}(?!\d))"

_STATS = re.compile(
    "|".join(
        [
            rf"(?P<range>{_START}{_PHONE}(?:{_CUR}\s?)?{_NUM}(?:{_SCALE}|{_MULT})?\s?(?:[-–—]|\s+to\s+)\s?"
            rf"(?:{_CUR}\s?)?{_NUM}(?:{_SCALE}|{_MULT})?(?:\s?%)?(?![-–—]?\d))",
            rf"(?P<money>{_CUR}\s?{_NUM}{_SCALE}?|{_START}{_CODE}\s?{_NUM}{_SCALE}?|{_START}{_NUM}{_SCALE}?\s?{_CODE}(?![A-Za-z]))",
            rf"(?P<percent>{_START}{_SIGN}?{_NUM}\s?%\+?)",
            rf"(?P<plus>{_START}{_NUM}{_SCALE}?\+)",
            rf"(?P<multiple>{_START}{_NUM}{_MULT})",
        ]
    )
)
_CURRENCY_CODES = frozenset(_CODE[3:-1].split("|"))
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")
_VOWEL_GROUP = re.compile(r"[aeiouy]+")


def _nfkc_with_map(text: str) -> tuple[str, list[int]]:
    """NFKC copy of `text` plus, for each character of the copy, its index in the original."""
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        norm = unicodedata.normalize("NFKC", ch)
        out.append(norm)
        index.extend([i] * len(norm))
    return "".join(out), index


def extract_stats(text: str | None) -> list[dict[str, str]]:
    """Distinct stats in order of first appearance: [{"kind": range|money|percent|plus|multiple, "text": as written}].

    Phone-number shapes (555-1234, 1-800-555-0199) are not stats.
    """
    if not text:
        return []
    norm, index = _nfkc_with_map(text)
    stats: list[dict[str, str]] = []
    seen: set[str] = set()
    for m in _STATS.finditer(norm):
        start, end = index[m.start()], index[m.end() - 1] + 1
        written = text[start:end]
        if written not in seen:  # one entry per distinct stat text
            seen.add(written)
            stats.append({"kind": m.lastgroup or "", "text": written})
    return stats


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def find_competitors(text: str | None, names: list[str]) -> list[str]:
    """Brand names (as configured) mentioned in `text`, in order of first mention, each once."""
    if not text or not names:
        return []
    by_pattern = {}
    for name in sorted({n for n in names if n.strip()}, key=lambda n: (-len(n), n)):
        words = _fold(name).split()
        by_pattern.setdefault(r"\s+".join(re.escape(w) for w in words), name)
    alternation = "|".join(f"(?P<b{i}>{p})" for i, p in enumerate(by_pattern))
    regex = re.compile(rf"(?<!\w)(?:{alternation})(?!\w)")
    groups = list(by_pattern.values())
    found: list[str] = []
    for m in regex.finditer(_fold(text)):
        name = groups[int((m.lastgroup or "b0")[1:])]
        if name not in found:
            found.append(name)
    return found


def is_question(text: str | None) -> bool:
    """True when the opening sentence is a question."""
    sentences = split_sentences(text)
    return bool(sentences) and sentences[0].endswith(("?", "？"))


def count_syllables(word: str) -> int:
    w = word.lower()
    n = len(_VOWEL_GROUP.findall(w))
    if n > 1 and w.endswith("e") and not (w.endswith("le") and len(w) > 2 and w[-3] not in "aeiouy"):
        n -= 1  # silent final e ("pipe"), but not consonant + "le" ("table")
    return max(1, n)


MIN_WORDS_FOR_READING_LEVEL = 8


def reading_ease(text: str | None) -> float | None:
    """Flesch reading ease, rounded to one decimal; None under MIN_WORDS_FOR_READING_LEVEL words."""
    if not text:
        return None
    words = _WORD.findall(unicodedata.normalize("NFKC", text))
    if len(words) < MIN_WORDS_FOR_READING_LEVEL:
        return None
    sentences = max(1, len(split_sentences(text)))
    syllables = sum(count_syllables(w) for w in words)
    score = 206.835 - 1.015 * (len(words) / sentences) - 84.6 * (syllables / len(words))
    return round(score, 1)


_DIGITS = re.compile(r"\d+")
_ACRONYM_BEFORE = re.compile(r"([A-Z]{2,})[\s-]+$")


def contains_number(text: str) -> bool:
    """A number a reader would see as one: not glued to letters (B2B, Q3, H1, COVID-19) and not a
    designator after an acronym (ISO 27001, SOC 2). 3x, 20M+, $5k and USD 500 count."""
    norm = unicodedata.normalize("NFKC", text)
    for m in _DIGITS.finditer(norm):
        start = m.start()
        before = norm[start - 1] if start else ""
        if before.isalpha() or (before in "-‐" and start >= 2 and norm[start - 2].isalpha()):
            continue
        acronym = _ACRONYM_BEFORE.search(norm[:start])
        if acronym and acronym.group(1) not in _CURRENCY_CODES:
            continue
        return True
    return False


def compute_facts(texts: str | list[str], competitor_names: list[str]) -> dict[str, Any]:
    """Facts over an element's text fields (one string, or one per field in display order).

    `is_question` is True when any field's opening sentence is a question; the other facts
    are computed over the fields joined by newlines.
    """
    fields = [texts] if isinstance(texts, str) else [t for t in texts if t]
    text = "\n".join(fields)
    return {
        "word_count": len(text.split()),
        "char_count": len(text),
        "contains_number": contains_number(text),
        "stats": extract_stats(text),
        "named_competitors": find_competitors(text, competitor_names),
        "is_question": any(is_question(f) for f in fields),
        "reading_level": reading_ease(text),
    }
