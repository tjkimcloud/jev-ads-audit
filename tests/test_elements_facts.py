import pytest

from adsaudit.elements.facts import (
    compute_facts,
    count_syllables,
    extract_stats,
    find_competitors,
    is_question,
    reading_ease,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("98% accuracy on direct dials", [("percent", "98%")]),
        ("Bounce rates over 5.5 %?", [("percent", "5.5 %")]),
        ("10,000+ teams find buyers", [("plus", "10,000+")]),
        ("Know which tools 20M+ companies use", [("plus", "20M+")]),
        ("$0 per record", [("money", "$0")]),
        ("Save $1.5M a year, or €200k", [("money", "$1.5M"), ("money", "€200k")]),
        ("3x more conversations per rep", [("multiple", "3x")]),
        ("books 2.5× more meetings", [("multiple", "2.5×")]),
        ("Cut costs 20-30%", [("range", "20-30%")]),
        ("Cut costs 20–30% this year", [("range", "20–30%")]),
        ("3 to 5 meetings a week", [("range", "3 to 5")]),
        ("$10-$20 per seat", [("range", "$10-$20")]),
        # Full-width text is matched through its NFKC form, but reported as written.
        ("９８％ accuracy", [("percent", "９８％")]),
        ("３ｘ more", [("multiple", "３ｘ")]),
        # Multiples, signs, trailing plus, ranges of multiples, currency codes.
        ("3X more pipeline", [("multiple", "3X")]),
        ("+40% reply rate", [("percent", "+40%")]),
        ("bounce rates drop -30% in a month", [("percent", "-30%")]),
        ("50%+ of teams", [("percent", "50%+")]),
        ("2x-3x more meetings", [("range", "2x-3x")]),
        ("Plans from USD 500 a month", [("money", "USD 500")]),
        ("Plans from 500 USD a month", [("money", "500 USD")]),
        ("98% accuracy, 98% coverage", [("percent", "98%")]),  # deduped by text
        # Phone numbers are not stats.
        ("Call 555-1234 now", []),
        ("Call 1-800-555-0199 today", []),
        # Not stats.
        ("B2B data for 2026", []),
        ("Max export", []),
        ("Talk to sales", []),
        ("Our 2026 benchmark covers 400 sales teams", []),
    ],
)
def test_extract_stats(text, expected):
    assert [(s["kind"], s["text"]) for s in extract_stats(text)] == expected


def test_stats_in_order_of_appearance():
    stats = extract_stats("3x meetings, 98% accuracy, $0 per record, 10,000+ teams")
    assert [s["text"] for s in stats] == ["3x", "98%", "$0", "10,000+"]


NAMES = ["Acme Data", "Globex Leads", "Initech Intel", "Globex"]


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Tired of Globex Leads credit limits?", ["Globex Leads"]),
        ("tired of GLOBEX LEADS limits", ["Globex Leads"]),
        ("Acme Data vs Initech Intel", ["Acme Data", "Initech Intel"]),
        ("A Globexian approach", []),  # word-bounded: Globexian is not Globex
        ("Globex's new plan", ["Globex"]),
        ("Switch from Globex Leads today", ["Globex Leads"]),  # longest name wins, no double count
        ("Globex  Leads, with two spaces", ["Globex Leads"]),
        ("ＧＬＯＢＥＸ ＬＥＡＤＳ in full width", ["Globex Leads"]),
        ("AcmeData written together", []),
        (None, []),
    ],
)
def test_find_competitors(text, expected):
    assert find_competitors(text, NAMES) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("How many deals did you lose?", True),
        ("Tired of credit limits? Switch now.", True),  # the opening sentence is a question
        ("Switch now. Why wait?", False),
        ("No question here.", False),
        ("", False),
    ],
)
def test_is_question(text, expected):
    assert is_question(text) is expected


@pytest.mark.parametrize("word, n", [("data", 2), ("the", 1), ("verified", 3), ("pipe", 1), ("table", 2), ("a", 1), ("rhythm", 1)])
def test_count_syllables(word, n):
    assert count_syllables(word) == n


def test_reading_ease():
    easy = reading_ease("The cat sat on the mat. It was fun.")
    hard = reading_ease(
        "Comprehensive organizational verification methodologies substantially improve "
        "telecommunication connectivity outcomes."
    )
    assert easy > 90 > 0 > hard
    assert reading_ease("") is None


def test_compute_facts_shape():
    facts = compute_facts("Tired of Globex Leads credit limits? 98% accuracy, 3x faster.", ["Globex Leads", "Acme Data"])
    assert facts == {
        "word_count": 10,
        "char_count": 61,
        "contains_number": True,
        "stats": [{"kind": "percent", "text": "98%"}, {"kind": "multiple", "text": "3x"}],
        "named_competitors": ["Globex Leads"],
        "is_question": True,
        "reading_level": facts["reading_level"],
    }
    assert isinstance(facts["reading_level"], float)


def test_compute_facts_full_width_number():
    assert compute_facts("Ｎｏ．１ choice", [])["contains_number"] is True


@pytest.mark.parametrize(
    "text, expected",
    [
        ("B2B data", False), ("Q3 pipeline", False), ("H1 planning", False), ("COVID-19 recovery", False),
        ("ISO 27001 certified", False), ("3x more", True), ("20M+ companies", True), ("98% accuracy", True),
        ("$5k saved", True), ("Get 50 free leads", True), ("Plans from USD 500", True),
    ],
)
def test_contains_number(text, expected):
    assert compute_facts(text, [])["contains_number"] is expected


def test_is_question_per_field():
    assert compute_facts(["Stop guessing.", "Who is calling first?"], [])["is_question"] is True
    assert compute_facts(["Stop guessing. Why wait?"], [])["is_question"] is False


def test_reading_level_needs_eight_words():
    assert reading_ease("Clean data in, pipeline out.") is None
    assert reading_ease("one two three four five six seven eight") is not None
