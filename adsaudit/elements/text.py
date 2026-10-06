"""Text helpers for element extraction: truncation, sentences, first lines, opening windows."""

from __future__ import annotations

import re

_CLOSERS = "\"'”’»)]」』"
# A Latin ender needs whitespace after it (and any closing quotes/brackets); a CJK ender doesn't.
_BOUNDARY = re.compile(rf"(?P<latin>[.!?…]+[{re.escape(_CLOSERS)}]*)\s+|(?P<cjk>[。！？]+[{re.escape(_CLOSERS)}]*)\s*")
_TERMINAL = (".", "!", "?", "…", "。", "！", "？")
ABBREVIATIONS = frozenset(
    "e.g. i.e. u.s. u.k. mr. mrs. ms. dr. vs. inc. ltd. etc. co. corp. st. jr. sr. no. approx.".split()
)
_INITIALS = re.compile(r"(?:[A-Za-z]\.)+")
_LAST_TOKEN = re.compile(r"\S+$")

WORDS_PER_SECOND_CAP = 4
"""Upper bound on speech rate, used to cap an opening window when a transcript has no punctuation."""


def truncate_at_word(text: str, cutoff: int) -> tuple[str, bool]:
    """The text a reader sees before "see more": cut at the last word boundary at or before `cutoff`.

    Returns (visible text without trailing whitespace, whether anything was cut). A boundary is
    any whitespace; when the cutoff lands right before whitespace the word before it is whole.
    A single word longer than the cutoff is cut hard at the cutoff.
    """
    if len(text) <= cutoff:
        return text, False
    if text[cutoff].isspace():
        return text[:cutoff].rstrip(), True
    head = text[:cutoff]
    for i in range(len(head) - 1, -1, -1):
        if head[i].isspace():
            return head[:i].rstrip(), True
    return head, True


def _is_abbreviation(line: str, end: int) -> bool:
    """Whether the token ending at `end` (just after its period) is an abbreviation or initials."""
    token = _LAST_TOKEN.search(line[:end])
    if token is None:
        return False
    word = token.group(0).lstrip(_CLOSERS + "(\"'“‘[")
    return word.lower() in ABBREVIATIONS or bool(_INITIALS.fullmatch(word))


def _split_line(line: str) -> list[str]:
    out, start = [], 0
    for m in _BOUNDARY.finditer(line):
        rest = line[m.end():]
        if not rest:
            break
        if m.group("latin"):
            if rest[0].islower():
                continue  # "Wait... what?" is one sentence
            punct = m.group("latin").rstrip(_CLOSERS)
            if punct == "." and _is_abbreviation(line, m.start() + len(punct)):
                continue
        out.append(line[start : m.end("latin") if m.group("latin") else m.end("cjk")].strip())
        start = m.end()
    out.append(line[start:].strip())
    return [s for s in out if s]


def split_sentences(text: str | None) -> list[str]:
    """Split into sentences, and always at line breaks. Drops empties.

    A sentence ends at . ! ? … (optionally followed by closing quotes or brackets) plus
    whitespace, unless the next token starts lowercase, or the period ends an abbreviation in
    ABBREVIATIONS ("e.g.", "U.S.", "Inc.") or a run of single-letter initials ("J.R.R.").
    CJK enders 。！？ end a sentence with or without whitespace after them.
    """
    if not text:
        return []
    out: list[str] = []
    for line in text.splitlines():
        out.extend(_split_line(line))
    return out


def ends_sentence(text: str) -> bool:
    return text.rstrip().rstrip(_CLOSERS).endswith(_TERMINAL)


def first_line(text: str | None) -> str | None:
    """The first non-blank line, stripped; None when there is none."""
    if not text:
        return None
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return None


def opening_window(transcript: str | None, seconds: int) -> str | None:
    """Approximate the first `seconds` of speech from a plain-text transcript.

    Transcripts carry no timestamps yet, so the window is a word budget of WORDS_PER_SECOND_CAP
    words per second: whole sentences are added while they fit. The first sentence is always
    included, cut to the budget when it alone is longer (transcripts without punctuation).
    """
    sentences = split_sentences(transcript)
    if not sentences:
        return None
    cap = seconds * WORDS_PER_SECOND_CAP
    words = sentences[0].split()[:cap]
    for sentence in sentences[1:]:
        more = sentence.split()
        if len(words) + len(more) > cap:
            break
        words += more
    return " ".join(words)
