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


@pytest.mark.parametrize(
    "text",
    ["営業チームのための検証済み連絡先データ", "Проверенные контактные данные для отдела продаж", "بيانات اتصال موثقة لفريق المبيعات"],
)
def test_non_latin_script_is_not_english(text):
    assert is_english(text) is False


def test_mostly_latin_with_some_other_script_is_english():
    assert is_english("Verified contact data for sales teams in 東京") is True


def test_words_common_in_english_copy_are_not_foreign_evidence():
    from adsaudit.elements.language import FOREIGN

    assert "pour" not in FOREIGN and "die" not in FOREIGN
    assert is_english("Pour die-hard reps a coffee; pour data into the CRM") is True
