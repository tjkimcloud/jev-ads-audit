"""A small built-in English check (spec 3.4), no dependency.

Common-word ratio: count words from a list of very common English function words and from a
list of common function words in other Latin-script ad languages (German, French, Spanish,
Italian, Portuguese, Dutch). Text is non-English when it has at least MIN_FOREIGN foreign common words and more
foreign than English ones. Brand names are removed first so "Acme Data en ..." doesn't turn on
a brand's spelling. Text where more than half the letters are outside the Latin script
(Japanese, Cyrillic, Arabic, ...) is non-English.

Known bias: the check errs toward English. Short or word-poor text with no foreign evidence
("Verified data. Flat price.") counts as English so terse English ads aren't lost, and so does
short Latin-script foreign copy with fewer than MIN_FOREIGN function words ("Kontaktdaten,
die stimmen"): those false negatives reach Jev as if English. Words common in English copy
("pour", "die", "per", "con", "sin") are left out of the foreign list.
"""

from __future__ import annotations

import re
import unicodedata

MIN_FOREIGN = 2

ENGLISH = frozenset(
    """
    a about after all an and any are as at be because been but by can could did do does
    don't for from get had has have how i if in into is it it's its just more most my no
    not now of on one or our out over so than that the their them then there they this to
    up us was we were what when where which who why will with without you your you're
    """.split()
)

FOREIGN = frozenset(
    """
    der das und ist nicht mit für ihr ihre ihnen sie wir keine kein jetzt bei auf ein eine
    einen zu von im dem den des auch noch mehr
    le la les et est avec vos votre nous vous leurs qui une du au aux sur dans ou
    el los las para por una del su sus muy es
    il che di non sono gli della delle
    não com uma seu sua às
    het een van voor zonder uw niet met ook
    """.split()
)

_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def _is_latin(ch: str) -> bool:
    return ch.isascii() or "LATIN" in unicodedata.name(ch, "")


def is_english(text: str | None, ignore: list[str] | tuple[str, ...] = ()) -> bool:
    if not text:
        return True
    folded = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    for name in sorted(ignore, key=len, reverse=True):
        if name.strip():
            folded = re.sub(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", " ", folded)
    letters = [ch for ch in folded if ch.isalpha()]
    if letters and sum(not _is_latin(ch) for ch in letters) * 2 > len(letters):
        return False
    words = _WORD.findall(folded)
    english = sum(w in ENGLISH for w in words)
    foreign = sum(w in FOREIGN for w in words)
    return not (foreign >= MIN_FOREIGN and foreign > english)
