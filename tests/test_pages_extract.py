"""Landing-page block extraction on fictional HTML (stdlib parser, no network)."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from adsaudit.pages.extract import HERO_WORDS, MAX_CTAS, MAX_PROOF, classify, extract_page
from adsaudit.pages.fetch import decode_html

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pages"


def page(name: str):
    return extract_page((FIXTURES / name).read_text(encoding="utf-8"))


def test_title_h1_and_hero_on_a_product_page():
    b = page("acme_product.html")
    assert b.title == "Verified direct dials | Acme Data"
    assert b.h1 == "Direct dials that actually connect"
    # Hero = the text after the first h1, up to the next h2 (no layout without a browser).
    assert b.hero_text == (
        "Acme Data verifies every mobile number before your reps dial, so connect rates go up and wasted "
        "calls go down. Start free trial Book a demo"
    )


def test_hero_is_capped_and_falls_back_to_body_text_without_h1():
    words = " ".join(f"w{i}" for i in range(100))
    b = extract_page(f"<html><body><p>{words}</p></body></html>")
    assert b.h1 is None
    assert b.hero_text.split() == [f"w{i}" for i in range(HERO_WORDS)]


def test_hidden_script_style_nav_and_footer_text_stay_out_of_lines():
    b = page("acme_product.html")
    text = "\n".join(b.lines)
    for absent in ("Hidden promo text", "Another invisible block", "not visible", "Copyright", "Log in",
                   "Product", "dataLayer", "1-10"):
        assert absent not in text
    assert "98% direct-dial accuracy, checked every 30 days." in b.lines


def test_ctas_need_an_action_verb_and_skip_login_and_footer_links():
    b = page("acme_product.html")
    assert b.ctas == ("Book a demo", "Start free trial", "Get started")  # deduped, document order
    many = "".join(f'<a href="/{i}">Get offer {i}</a>' for i in range(20))
    assert len(extract_page(f"<body>{many}<a>Sign in</a></body>").ctas) == MAX_CTAS
    assert extract_page("<body><a>Sign in</a><a>About us</a><button>Talk to sales</button></body>").ctas == (
        "Talk to sales",
    )


def test_forms_count_fields_and_leave_out_search():
    b = page("acme_product.html")
    assert b.forms == ({"fields": 3},)  # email, company, size; hidden and submit don't count


def test_embedded_third_party_form_is_unknown():
    b = page("globex_embedded_form.html")
    assert b.forms == ({"fields": "unknown", "provider": "hubspot"},)
    marketo = extract_page('<body><form id="mktoForm_1"></form><script src="//app.example/js/forms2/js/forms2.min.js">'
                           "</script></body>")
    assert {"fields": "unknown", "provider": "marketo"} in marketo.forms
    pardot = extract_page('<body><iframe src="https://go.pardot.com/l/0/0/x"></iframe></body>')
    assert pardot.forms == ({"fields": "unknown", "provider": "pardot"},)


def test_proof_blocks_by_kind():
    b = page("acme_product.html")
    kinds = [p["kind"] for p in b.proof_blocks]
    assert kinds == ["stat", "stat", "logos", "logos", "testimonial", "rating"]
    texts = [p["text"] for p in b.proof_blocks]
    assert "98% direct-dial accuracy, checked every 30 days." in texts
    assert "Trusted by 2,000+ revenue teams" in texts
    assert "1 review-site badge image" in texts
    assert not any("$49" in t for t in texts)  # a price is not proof
    assert len(b.proof_blocks) <= MAX_PROOF


def test_testimonial_wrapper_is_not_a_second_testimonial():
    html = ('<body><div class="testimonials"><blockquote>Initech Intel gave our team a clean list of accounts '
            "every single Monday.</blockquote><p>More praise</p></div></body>")
    quotes = [p for p in extract_page(html).proof_blocks if p["kind"] == "testimonial"]
    assert len(quotes) == 1
    assert extract_page('<body><div class="preview">a b c d e f g h i j</div></body>').proof_blocks == ()


def test_pricing_presence():
    assert page("acme_product.html").pricing_present is True
    assert page("globex_embedded_form.html").pricing_present is False
    assert extract_page("<body><h2>Plans</h2><p>Team $99</p></body>").pricing_present is True
    assert extract_page("<body><p>Save $500 on your first order</p></body>").pricing_present is False


def test_tracking_tags():
    assert page("acme_product.html").tags_found == ("linkedin_insight", "meta_pixel", "google_tag")
    assert page("globex_embedded_form.html").tags_found == ("google_tag_manager",)
    assert extract_page('<body><script src="https://ads.openai.com/p.js"></script></body>').tags_found == (
        "openai_pixel",
    )
    assert extract_page('<body><script src="https://cdn.example/openai-lookalike.js"></script></body>').tags_found == ()


def test_content_hash_follows_visible_text_only():
    base = "<html><head><title>Acme</title>{script}</head><body><h1>Hi</h1><p>{text}</p></body></html>"
    a = extract_page(base.format(script="<script>var nonce='1'</script>", text="Verified data"))
    b = extract_page(base.format(script="<script>var nonce='2'</script>", text="Verified data"))
    c = extract_page(base.format(script="", text="Verified data, now faster"))
    assert a.content_hash == b.content_hash
    assert a.content_hash != c.content_hash


def test_unclosed_head_and_broken_markup_still_parse():
    b = extract_page("<html><head><title>Globex</title><body><h1>Leads</h1><p>Fresh leads <b>daily</p></div></body>")
    assert b.title == "Globex" and b.h1 == "Leads"
    assert "Fresh leads daily" in b.lines


def test_deeply_unclosed_markup_stays_fast():
    start = time.monotonic()
    b = extract_page("<body><h1>Acme</h1>" + "<div>x " * 100_000 + "</div>" * 10)
    assert time.monotonic() - start < 10 and b.h1 == "Acme"


def test_title_inside_svg_is_ignored():
    b = extract_page('<body><svg><title>icon</title></svg><h1>Acme</h1></body>')
    assert b.title is None


@pytest.mark.parametrize("html, status", [
    ("<html><head><title>Just a moment...</title></head><body>Checking your browser</body></html>", "blocked"),
    ("<body><h1>Sign in to Initech</h1><form><input name=u><input type=password name=p></form></body>", "gated"),
    ("<body><div id=root></div><script>render()</script></body>", "error"),
])
def test_classify_refines_an_http_ok_page(html, status):
    assert classify(extract_page(html))[0] == status


def test_classify_login_redirect_and_ok():
    ok = page("acme_product.html")
    assert classify(ok, "https://acme-data.example/product", "https://acme-data.example/product") == ("ok", None)
    assert classify(ok, "https://acme-data.example/login", "https://acme-data.example/product")[0] == "gated"


def test_decode_uses_header_then_meta_charset():
    data = '<meta charset="iso-8859-1"><p>café</p>'.encode("latin-1")
    assert "café" in decode_html(data)
    assert "café" in decode_html("<p>café</p>".encode("utf-8"), "text/html; charset=utf-8")
    assert decode_html(b"<p>x</p>", "text/html; charset=bogus-charset") == "<p>x</p>"
