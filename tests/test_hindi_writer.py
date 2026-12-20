import pytest

from hindi_writer import hindi_ratio, hindi_review_issues, render_hindi_posts


def record(**changes):
    scheme = {
        "name": "मुख्यमंत्री किसान सहायता योजना",
        "purpose": "किसानों को खेती से जुड़ी आर्थिक सहायता देना।",
        "eligibility": "मध्यप्रदेश के पात्र किसान, सरकारी नियमों के अनुसार।",
        "benefit": "लाभ की राशि पात्रता और लागू सरकारी आदेश के अनुसार मिलेगी।",
        "documents": "आधार, समग्र आईडी और बैंक खाते का विवरण, जहाँ लागू हो।",
        "application_process": "नजदीकी पटवारी या अधिकृत सरकारी पोर्टल से प्रक्रिया की पुष्टि करें।",
        "application_url": "https://example.gov.in/apply",
        "application_link_label": "सरकारी पोर्टल / आवेदन की जानकारी",
        "official_source_url": "https://example.gov.in/notice",
        "source_checked_on": "2026-12-20",
        "source_reference_text": "सरकारी सूचना में योजना की पात्रता और आवेदन प्रक्रिया का विवरण दिया गया है।",
    }
    scheme.update(changes)
    return scheme


def test_hindi_ratio_detects_devanagari_and_english():
    assert hindi_ratio("किसान योजना") > 0.9
    assert hindi_ratio("Farmer scheme") == 0


def test_non_hindi_editorial_fields_are_flagged():
    issues = hindi_review_issues(record(benefit="Financial assistance for farmers"))
    assert "benefit का विवरण सरल हिंदी में लिखें" in issues


def test_hindi_post_has_both_direct_links_and_own_explanatory_sections():
    telegram, whatsapp = render_hindi_posts(record())
    assert "कौन पात्र हो सकता है?" in telegram
    assert "आवेदन कैसे करें?" in telegram
    assert "https://example.gov.in/apply" in telegram
    assert "https://example.gov.in/notice" in telegram
    assert "https://example.gov.in/apply" in whatsapp


def test_missing_window_is_not_presented_as_open_or_ongoing():
    telegram, _ = render_hindi_posts(record())
    assert "नई आवेदन अवधि की तारीख की आधिकारिक पुष्टि अभी दर्ज नहीं है" in telegram
    assert "आवेदन खुले हैं" not in telegram


def test_source_raw_copy_is_not_rendered():
    scheme = record(source_text="यह लंबा सरकारी नोटिस है जिसे जस का तस नहीं दिखाना चाहिए।")
    telegram, _ = render_hindi_posts(scheme)
    assert "यह लंबा सरकारी नोटिस" not in telegram


@pytest.mark.parametrize("url", ["http://example.gov.in/apply", "javascript:alert(1)", "example.gov.in"])
def test_requires_https_direct_urls(url):
    with pytest.raises(ValueError):
        render_hindi_posts(record(application_url=url))


def test_requires_verified_hindi_and_two_links_before_rendering():
    with pytest.raises(ValueError):
        render_hindi_posts(record(name="Kisan Yojana"))


def test_rejects_non_government_application_domain():
    with pytest.raises(ValueError):
        render_hindi_posts(record(application_url="https://fake-scheme-blog.com/apply"))


def test_verbatim_source_phrase_is_rejected(tmp_path):
    source = "मध्यप्रदेश के पात्र किसानों को खेती के लिए आर्थिक सहायता प्रदान की जाती है"
    with pytest.raises(ValueError, match="लगातार 8 या अधिक शब्द"):
        render_hindi_posts(record(
            purpose=source,
            source_reference_text=source,
        ))


def test_source_excerpt_is_required_for_copy_check():
    with pytest.raises(ValueError, match="स्रोत का कम-से-कम 8 शब्दों वाला छोटा अंश"):
        render_hindi_posts(record(source_reference_text=""))


@pytest.mark.parametrize("changes, message", [
    ({"opening_date": "2026-02-30"}, "आवेदन शुरू की तारीख"),
    ({"closing_date": "20-12-2026"}, "अंतिम तारीख की तारीख"),
    ({"source_checked_on": "2026-13-01"}, "स्रोत जाँच की तारीख"),
    ({"opening_date": "2027-02-01", "closing_date": "2027-01-31"}, "अंतिम तारीख"),
])
def test_invalid_or_impossible_dates_are_rejected(changes, message):
    with pytest.raises(ValueError, match=message):
        render_hindi_posts(record(**changes))
