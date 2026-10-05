import pytest

from adsaudit.elements.text import first_line, opening_window, split_sentences, truncate_at_word


@pytest.mark.parametrize(
    "text, cutoff, expected, truncated",
    [
        ("Short text.", 150, "Short text.", False),
        ("exactly ten", 11, "exactly ten", False),
        # The cutoff falls inside a word: cut at the last boundary before it.
        ("Stop dialing dead numbers today", 15, "Stop dialing", True),
        # The cutoff falls right on a space: the word before it is whole.
        ("Stop dialing dead numbers", 12, "Stop dialing", True),
        # The cutoff falls right after a word: that word is whole (boundary at the cutoff).
        ("Stop dialing dead numbers", 13, "Stop dialing", True),
        # Newlines are boundaries too; trailing whitespace is dropped.
        ("First line\n\nSecond line here", 14, "First line", True),
        # One long word with no boundary before the cutoff: hard cut.
        ("Supercalifragilistic", 5, "Super", True),
        ("", 10, "", False),
        ("Anything", 0, "", True),
    ],
)
def test_truncate_at_word(text, cutoff, expected, truncated):
    assert truncate_at_word(text, cutoff) == (expected, truncated)


def test_truncate_never_splits_a_word():
    text = "Your reps waste hours on bad numbers. Bad data kills pipeline."
    for cutoff in range(len("Your"), len(text)):  # below 4 the first word is cut hard (tested above)
        cut, _ = truncate_at_word(text, cutoff)
        assert len(cut) <= cutoff
        words = text.split()
        assert all(w in words for w in cut.split()), (cutoff, cut)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("One. Two! Three? Four", ["One.", "Two!", "Three?", "Four"]),
        ("Line one\nLine two", ["Line one", "Line two"]),
        ("Paragraph.\n\nNext paragraph.", ["Paragraph.", "Next paragraph."]),
        ("98.5% accuracy. Really.", ["98.5% accuracy.", "Really."]),
        ("  ", []),
        ("Wait... what?", ["Wait...", "what?"]),
    ],
)
def test_split_sentences(text, expected):
    assert split_sentences(text) == expected


def test_first_line():
    assert first_line("  \nFirst\nSecond") == "First"
    assert first_line("Only") == "Only"
    assert first_line(None) is None
    assert first_line(" \n ") is None


def test_opening_window_is_first_sentence():
    assert opening_window("Okay, real talk. Our rate doubled.", 3) == "Okay, real talk."


def test_opening_window_caps_unpunctuated_transcripts():
    words = " ".join(f"w{i}" for i in range(50))
    assert opening_window(words, 3) == " ".join(f"w{i}" for i in range(12))  # 4 words per second
    assert opening_window(words, 5) == " ".join(f"w{i}" for i in range(20))
    assert opening_window(None, 3) is None
