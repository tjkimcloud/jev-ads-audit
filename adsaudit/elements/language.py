"""A small built-in English check (spec 3.4), no dependency.

Common-word ratio: count words from a list of very common English function words and from a
list of common function words in other Latin-script ad languages (German, French, Spanish,
Italian, Portuguese, Dutch), leaving out words that are also ordinary English ("per", "con",
"sin"). Text is non-English when it has at least MIN_FOREIGN foreign common words and more
foreign than English ones. Short or word-poor text with no foreign
evidence ("Verified data. Flat price.") counts as English, so terse English ads aren't lost.
Brand names are removed first so "Acme Data en ..." doesn't turn on a brand's spelling.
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
    der die das und ist nicht mit für ihr ihre ihnen sie wir keine kein jetzt bei auf ein eine
    einen zu von im dem den des auch noch mehr
    le la les et est pour avec vos votre nous vous leurs qui une du au aux sur dans ou
    el los las para por una del su sus muy es
    il che di non sono gli della delle
    não com uma seu sua às
    het een van voor zonder uw niet met ook
    """.split()
)

_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?")


def is_english(text: str | None, ignore: list[str] | tuple[str, ...] = ()) -> bool:
    if not text:
        return True
    folded = unicodedata.normalize("NFKC", text).casefold().replace("’", "'")
    for name in sorted(ignore, key=len, reverse=True):
        if name.strip():
            folded = re.sub(rf"(?<!\w){re.escape(name.casefold())}(?!\w)", " ", folded)
    words = _WORD.findall(folded)
    english = sum(w in ENGLISH for w in words)
    foreign = sum(w in FOREIGN for w in words)
    return not (foreign >= MIN_FOREIGN and foreign > english)
