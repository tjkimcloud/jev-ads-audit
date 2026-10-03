"""Text helpers for element extraction: truncation, sentences, first lines, opening windows."""

from __future__ import annotations

import re

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
_TERMINAL = ("." , "!", "?", "…")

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


def split_sentences(text: str | None) -> list[str]:
    """Split on terminal punctuation followed by whitespace, and on line breaks. Drops empties."""
    if not text:
        return []
    out = []
    for line in text.splitlines():
        out.extend(s.strip() for s in _SENTENCE_END.split(line) if s.strip())
    return out


def ends_sentence(text: str) -> bool:
    return text.rstrip().endswith(_TERMINAL)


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

    Transcripts carry no timestamps yet, so the opening window is the first sentence, capped
    at WORDS_PER_SECOND_CAP words per second for transcripts without punctuation.
    """
    sentences = split_sentences(transcript)
    if not sentences:
        return None
    words = sentences[0].split()
    return " ".join(words[: seconds * WORDS_PER_SECOND_CAP])
