import pytest

from adsaudit.elements.language import is_english


@pytest.mark.parametrize(
    "text",
    [
        "Verifizierte Kontaktdaten für Ihr Vertriebsteam. Keine Kreditlimits, keine Überraschungen "
        "bei der Abrechnung. Jetzt kostenlos testen.",
        "Rejoignez 10 000 équipes commerciales qui trouvent leurs acheteurs avec Globex Leads.",
        "Datos de contacto verificados para su equipo de ventas, sin límites de créditos.",
        "Geverifieerde contactgegevens voor uw verkoopteam, zonder limieten en zonder verrassingen.",
    ],
)
def test_non_english(text):
    assert is_english(text, ignore=["Globex Leads"]) is False


@pytest.mark.parametrize(
    "text",
    [
        "Your reps waste hours on bad numbers. Bad data kills pipeline.",
        "Verified data. Flat price. Try Acme Data",  # no common words at all: no evidence against English
        "Clean data in, pipeline out.",
        "50 free leads. No card needed.",
        "Don't let your pipeline die.",  # one word that is also German is not enough
        "",
        "98%",
        "Acme Data en Globex Leads",  # brand names are ignored; one foreign word is not enough
    ],
)
def test_english_or_unknown(text):
    assert is_english(text, ignore=["Acme Data", "Globex Leads"]) is True


def test_english_words_shared_with_other_languages_do_not_flip_it():
    assert is_english("Cost per rep, per day, per seat") is True
