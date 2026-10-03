import pytest

from adsaudit.urls import TRACKING_PARAMS, clean_url

CASES = [
    # tracking removal
    ("https://acme.example/pricing?utm_source=linkedin&utm_medium=paid&utm_campaign=q4",
     "https://acme.example/pricing"),
    ("https://acme.example/?gclid=abc&gbraid=x&wbraid=y", "https://acme.example/"),
    ("https://acme.example/demo?fbclid=1&li_fat_id=2&msclkid=3", "https://acme.example/demo"),
    ("https://acme.example/demo?mc_cid=1&mc_eid=2&_hsenc=3&_hsmi=4&hsCtaTracking=5", "https://acme.example/demo"),
    ("https://acme.example/demo?UTM_Source=x&plan=pro", "https://acme.example/demo?plan=pro"),
    # ref: only known tracker values go
    ("https://acme.example/demo?ref=linkedin", "https://acme.example/demo"),
    ("https://acme.example/demo?ref=partner-42", "https://acme.example/demo?ref=partner-42"),
    # param sort, repeated keys keep their order
    ("https://acme.example/s?b=2&a=1&c=3", "https://acme.example/s?a=1&b=2&c=3"),
    ("https://acme.example/s?tag=z&id=1&tag=a", "https://acme.example/s?id=1&tag=z&tag=a"),
    ("https://acme.example/s?empty=&a=1", "https://acme.example/s?a=1&empty="),
    # fragment drop
    ("https://acme.example/guide#section-2", "https://acme.example/guide"),
    # host and scheme case
    ("HTTPS://WWW.Acme.Example/Pricing", "https://www.acme.example/Pricing"),
    # default ports, explicit ports
    ("https://acme.example:443/a", "https://acme.example/a"),
    ("http://acme.example:80/a", "http://acme.example/a"),
    ("https://acme.example:8443/a", "https://acme.example:8443/a"),
    # trailing slash: stripped on non-root paths, root kept
    ("https://acme.example/pricing/", "https://acme.example/pricing"),
    ("https://acme.example", "https://acme.example/"),
    ("  https://acme.example/x  ", "https://acme.example/x"),
    # non-http and unparseable
    ("mailto:sales@acme.example", None),
    ("javascript:alert(1)", None),
    ("ftp://acme.example/file", None),
    ("acme.example/pricing", None),
    ("https://", None),
    ("http://[::1", None),
    ("https://acme.example:99999/", None),
    ("", None),
    (None, None),
]


@pytest.mark.parametrize("raw,expected", CASES)
def test_clean_url(raw, expected):
    assert clean_url(raw) == expected


def test_at_least_twenty_cases():
    assert len(CASES) >= 20


def test_idempotent():
    for raw, expected in CASES:
        if expected is not None:
            assert clean_url(expected) == expected


def test_credentials_are_dropped():
    assert clean_url("https://user:secret@acme.example/a") == "https://acme.example/a"


def test_tracking_list_is_a_module_constant():
    assert {"gclid", "fbclid", "li_fat_id", "msclkid"} <= TRACKING_PARAMS
