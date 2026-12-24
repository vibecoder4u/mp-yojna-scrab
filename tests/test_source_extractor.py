import json

import pytest
import requests
import source_extractor as extractor

from source_extractor import (
    build_hindi_draft,
    collect_registry_sources,
    extract_facts,
    extract_dates,
    fetch_source,
    is_government_url,
    record_new_pmkisan_events,
    scan_registry,
)


class FakeResponse:
    def __init__(self, text, *, url="https://example.gov.in/page", content_type="text/html"):
        self.text = text
        self.content = text.encode("utf-8")
        self.url = url
        self.headers = {"Content-Type": content_type}
        self.encoding = "utf-8"

    def raise_for_status(self):
        return None


def test_only_https_government_domains_are_accepted():
    assert is_government_url("https://pmkisan.gov.in/")
    assert is_government_url("https://district.nic.in/notice")
    assert not is_government_url("http://pmkisan.gov.in/")
    assert not is_government_url("https://pmkisan.gov.in.example.com/")
    assert not is_government_url("https://example.com/fake-gov")


def test_extracts_html_title_headings_and_visible_content():
    html = """<!doctype html><html><head><title>Scheme notice</title>
    <script>fake application closed</script></head><body>
    <h1>नई योजना की सूचना</h1><p>आवेदन की अंतिम तारीख 30 जनवरी 2027 है।</p><a href="/notices/current.pdf">सरकारी आदेश PDF</a>
    <style>.hidden{display:none}</style></body></html>"""
    response = FakeResponse(html, url="https://scheme.gov.in/")
    class Session:
        def get(self, *args, **kwargs):
            return response

    parsed = fetch_source("https://scheme.gov.in/", session=Session(), allow_reader_fallback=False)
    assert parsed["title"] == "Scheme notice"
    assert "नई योजना की सूचना" in parsed["headings"]
    assert "30 जनवरी 2027" in parsed["text"]
    assert "fake application closed" not in parsed["text"]
    assert parsed["retrieval_method"] == "direct"
    assert parsed["links"] == ["/notices/current.pdf"]


def test_reader_fallback_keeps_original_source_and_marks_review_only():
    class Session:
        def __init__(self):
            self.calls = 0
        def get(self, url, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise requests.exceptions.SSLError("TLS certificate chain failure")
            return FakeResponse(
                "Title: सरकारी सूचना\nURL Source: https://scheme.gov.in/\n"
                "Markdown Content:\nनई योजना में आवेदन की अंतिम तारीख 30 जनवरी 2027 है।"
                " पात्रता और दस्तावेज की जानकारी यहां दी गई है।",
                url="https://r.jina.ai/https://scheme.gov.in/",
                content_type="text/plain",
            )

    parsed = fetch_source("https://scheme.gov.in/", session=Session())
    assert parsed["source_url"] == "https://scheme.gov.in/"
    assert parsed["retrieval_method"] == "reader_proxy"
    assert "30 जनवरी 2027" in parsed["text"]
    assert parsed["direct_error"]


def test_refuses_non_government_urls_without_network_call():
    class Session:
        def get(self, *args, **kwargs):
            raise AssertionError("Should not call network for an unapproved URL")

    with pytest.raises(Exception, match="non-government"):
        fetch_source("https://example.com/fake", session=Session())


def test_extracts_amount_dates_and_relevant_hindi_evidence():
    text = (
        "योजना के अंतर्गत पात्र किसानों को ₹2,000 की सहायता दी जाएगी। "
        "आवेदन की अंतिम तारीख 30 जनवरी 2027 है। "
        "आवेदन के लिए आधार और बैंक पासबुक जरूरी है।"
    )
    facts = extract_facts(text)
    assert "₹2,000" in facts["amounts_found"]
    assert "2027-01-30" in facts["dates_found"]
    assert facts["benefit_evidence"]
    assert facts["deadline_evidence"]
    assert facts["application_evidence"]


def test_extracts_common_english_dates_and_ignores_impossible_dates():
    assert "2027-01-30" in extract_dates("Application closes on 30th January 2027")
    assert "2027-01-30" in extract_dates("Application closes on 30/01/2027")
    assert extract_dates("Application closes on 31/02/2027") == []


def test_registry_collects_unique_scheme_and_discovery_sources(tmp_path):
    registry = {
        "schemes": [
            {
                "id": "pm-kisan",
                "name_hi": "प्रधानमंत्री किसान सम्मान निधि",
                "scheme_info_url": "https://pmkisan.gov.in/",
                "sources": ["https://www.pib.gov.in/notice.pdf", "https://pmkisan.gov.in/"],
            }
        ],
        "discovery_sources": [
            {"name_hi": "योजना सूची", "url": "https://cmhelpline.mp.gov.in/schemes.aspx"}
        ],
    }
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    sources = collect_registry_sources(path)
    assert len(sources) == 3
    assert {s["scheme_id"] for s in sources} == {"pm-kisan", "discovery"}


def test_scan_baselines_then_queues_changed_source_without_copying_full_page(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "pm-kisan",
            "name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "scheme_info_url": "https://pmkisan.gov.in/",
            "sources": []
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"
    queue_path = tmp_path / "queue.json"

    class Session:
        def __init__(self):
            self.html = (
                "<html><head><title>PM-KISAN</title></head><body><h1>PM-KISAN update</h1>"
                "<p>Eligible farmers can check beneficiary status. This page contains official "
                "instructions for the PM-KISAN scheme and its registration process.</p></body></html>"
            )
        def get(self, url, **kwargs):
            return FakeResponse(self.html, url=url)

    session = Session()
    first = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session
    )
    assert first["new_baselines"] == 1
    assert first["review_candidates"] == 0

    session.html = (
        "<html><head><title>PM-KISAN new notice</title></head><body><h1>PM-KISAN update</h1>"
        "<p>Eligible farmers can check beneficiary status. This page contains official "
        "instructions for the PM-KISAN scheme and its registration process.</p>"
        "<p>Government notice: PM-KISAN 25th instalment will be released on 15 January 2027. "
        "Eligible farmers should check the official status. New instalment information is published.</p>"
        "</body></html>"
    )
    second = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session
    )
    assert second["changed_sources"] == 1
    assert second["review_candidates"] == 1

    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    item = queue["items"][0]
    assert item["publication_status"] == "review_required"
    assert item["event_candidates"]
    assert item["source_url"] == "https://pmkisan.gov.in/"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "text" not in state["sources"]["https://pmkisan.gov.in/"]
    assert state["sources"]["https://pmkisan.gov.in/"]["fingerprint"]


def test_scanner_does_not_treat_a_first_scan_as_a_new_notice(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example", "name_hi": "उदाहरण योजना",
            "scheme_info_url": "https://scheme.gov.in/"
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"
    queue_path = tmp_path / "queue.json"

    class Session:
        def get(self, url, **kwargs):
            return FakeResponse(
                "<html><title>Notice</title><body><p>New application and eligibility "
                "information for this government scheme is available now.</p></body></html>",
                url=url,
            )

    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=Session()
    )
    assert result["new_baselines"] == 1
    assert result["review_candidates"] == 0


def test_hindi_draft_contains_only_cautious_extracted_signals_and_source_link():
    draft = build_hindi_draft(
        "प्रधानमंत्री किसान सम्मान निधि",
        "https://pmkisan.gov.in/",
        {
            "dates_found": ["2027-01-15"],
            "amounts_found": ["₹2,000"],
            "eligibility_evidence": ["source sentence"],
            "benefit_evidence": ["source sentence"],
            "deadline_evidence": [],
            "application_evidence": [],
        },
        [],
    )
    assert "प्रधानमंत्री किसान सम्मान निधि" in draft
    # Generic change alerts must not publish loose values as confirmed facts.
    assert "2027-01-15" not in draft
    assert "₹2,000" not in draft
    assert "https://pmkisan.gov.in/" in draft
    assert "स्वचालित समीक्षा-मसौदा" in draft


def test_scanner_follows_pdf_links_found_inside_official_html(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example", "name_hi": "उदाहरण योजना",
            "scheme_info_url": "https://scheme.gov.in/"
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"
    queue_path = tmp_path / "queue.json"
    calls = []

    class PdfResponse:
        url = "https://scheme.gov.in/notices/current.pdf"
        headers = {"Content-Type": "application/pdf"}
        encoding = "utf-8"
        content = b"not a valid PDF"
        text = ""
        def raise_for_status(self):
            return None

    class Session:
        def get(self, url, **kwargs):
            calls.append(url)
            if url == "https://scheme.gov.in/":
                html = (
                    "<html><title>Scheme page</title><body><h1>Official notice</h1>"
                    "<p>Official scheme information and application guidance with enough text to extract.</p>"
                    "<a href='/notices/current.pdf'>Download notice</a></body></html>"
                )
                return FakeResponse(html, url=url)
            if url == "https://scheme.gov.in/notices/current.pdf":
                return PdfResponse()
            raise AssertionError(url)

    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=Session()
    )
    assert result["sources_total"] == 2
    assert "https://scheme.gov.in/notices/current.pdf" in calls
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["sources"]["https://scheme.gov.in/notices/current.pdf"]["last_change"] == "fetch_failed"


def test_pmkisan_baseline_filters_24th_and_allows_new_25th_notice_then_release():
    state = {
        "pmkisan_latest_confirmed_instalment": 24,
        "pmkisan_seen_events": {},
    }
    events = [
        {"instalment": 24, "event_type": "released", "event_date": "2026-10-30"},
        {"instalment": 25, "event_type": "upcoming", "event_date": "2027-01-15"},
    ]
    fresh = record_new_pmkisan_events(
        events, state, "https://pib.gov.in/press-release", "2026-12-20T00:00:00Z"
    )
    assert [(e["instalment"], e["event_type"]) for e in fresh] == [(25, "upcoming")]
    assert record_new_pmkisan_events(
        events, state, "https://pmkisan.gov.in/", "2026-12-21T00:00:00Z"
    ) == []

    released = record_new_pmkisan_events(
        [{"instalment": 25, "event_type": "released", "event_date": "2027-01-15"}],
        state, "https://pib.gov.in/release", "2027-01-15T00:00:00Z"
    )
    assert len(released) == 1
    assert state["pmkisan_latest_confirmed_instalment"] == 25
    assert record_new_pmkisan_events(
        [{"instalment": 25, "event_type": "released", "event_date": "2027-01-15"}],
        state, "https://pib.gov.in/release", "2027-01-16T00:00:00Z"
    ) == []


def test_first_scan_still_queues_a_new_instalment_above_saved_baseline(tmp_path, monkeypatch):
    baseline_path = tmp_path / "pmkisan_baseline.json"
    baseline_path.write_text(json.dumps({"latest_confirmed_instalment": 24}), encoding="utf-8")
    monkeypatch.setattr(extractor, "PMKISAN_BASELINE_PATH", baseline_path)

    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "pm-kisan",
            "name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "scheme_info_url": "https://pmkisan.gov.in/",
            "sources": []
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")

    class Session:
        def get(self, url, **kwargs):
            html = (
                "<html><head><title>PM-KISAN 25th Instalment Notice</title></head><body>"
                "<h1>PM-KISAN 25th Instalment</h1>"
                "<p>The government will release the 25th instalment of PM-KISAN on "
                "15 January 2027. Eligible farmers should check their official status "
                "and complete the required verification.</p></body></html>"
            )
            return FakeResponse(html, url=url)

    state_path, queue_path = tmp_path / "state.json", tmp_path / "queue.json"
    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=Session()
    )
    assert result["new_baselines"] == 1
    assert result["review_candidates"] == 1
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    candidate = queue["items"][0]
    assert candidate["change_type"] == "new_pmkisan_instalment_event"
    assert candidate["event_candidates"][0]["instalment"] == 25
    assert "25वीं किस्त" in candidate["draft_telegram_hi"]



def test_extracts_rss_feed_entries_and_linked_official_notice():
    xml = """<?xml version='1.0' encoding='utf-8'?>
    <rss version='2.0'><channel><title>PIB Press Releases</title>
      <item>
        <title>PM-KISAN 25th Instalment Announcement</title>
        <description>The Government will release the 25th instalment of PM-KISAN.</description>
        <link>https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999</link>
        <pubDate>Sun, 20 Dec 2026 09:00:00 +0530</pubDate>
      </item>
    </channel></rss>"""

    class Session:
        def get(self, url, **kwargs):
            return FakeResponse(xml, url=url, content_type="application/rss+xml")

    parsed = fetch_source(
        "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3",
        session=Session(),
        allow_reader_fallback=False,
    )
    assert parsed["kind"] == "rss"
    assert parsed["feed_entries"][0]["title"].startswith("PM-KISAN 25th")
    assert parsed["resources"][0]["resource_type"] == "feed_entry"
    assert parsed["resources"][0]["url"].startswith("https://www.pib.gov.in/PressReleasePage")


def test_html_links_keep_anchor_text_for_notice_discovery():
    class Session:
        def get(self, url, **kwargs):
            return FakeResponse(
                "<html><body><a href='/press/notice.aspx'>PM-KISAN 25th instalment press release</a>"
                "<a href='/login'>Login</a></body></html>",
                url=url,
            )

    parsed = fetch_source("https://scheme.gov.in/", session=Session(), allow_reader_fallback=False)
    notice = next(item for item in parsed["resources"] if item["url"].endswith("notice.aspx"))
    assert "25th instalment" in notice["label"]
    assert all(item["url"] != "/login" for item in parsed["resources"])


def test_fact_extraction_drops_page_counter_currency_fragments_and_unrelated_dates():
    facts = extract_facts(
        "Posted On: 10 January 2027\n"
        "Page number Rs.\n2 appears in the footer.\n"
        "The 25th instalment release date is 15 January 2027.\n"
        "Eligible farmers will receive ₹2,000 per instalment."
    )
    assert facts["dates_found"] == ["2027-01-15"]
    assert facts["amounts_found"] == ["₹2,000"]
    assert facts["date_evidence"]
    assert facts["amount_evidence"]


def test_source_change_on_generic_homepage_does_not_create_publishable_candidate(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example", "name_hi": "उदाहरण योजना",
            "scheme_info_url": "https://scheme.gov.in/"
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path, queue_path = tmp_path / "state.json", tmp_path / "queue.json"

    class Session:
        def __init__(self):
            self.html = (
                "<html><title>Scheme home</title><body>"
                "<p>Official government scheme overview and general application information.</p>"
                "</body></html>"
            )
        def get(self, url, **kwargs):
            return FakeResponse(self.html, url=url)

    session = Session()
    scan_registry(registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session)
    session.html += "<p>Last updated on 15 January 2027. Footer navigation changed.</p>"
    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session
    )
    assert result["changed_sources"] == 1
    assert result["review_candidates"] == 0


def test_rss_article_is_discovered_and_queued_as_a_new_pmkisan_notice(tmp_path, monkeypatch):
    baseline_path = tmp_path / "pmkisan_baseline.json"
    baseline_path.write_text(json.dumps({"latest_confirmed_instalment": 24}), encoding="utf-8")
    monkeypatch.setattr(extractor, "PMKISAN_BASELINE_PATH", baseline_path)

    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "pm-kisan",
            "name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "scheme_info_url": "https://pib.gov.in/RssMain.aspx?ModId=6",
            "sources": []
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")

    xml = """<?xml version='1.0' encoding='utf-8'?>
    <rss version='2.0'><channel><title>PIB Press Releases</title>
      <item>
        <title>PM-KISAN 25th Instalment Announcement</title>
        <description>PM-KISAN 25th instalment to be released on 15 January 2027.</description>
        <link>https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999</link>
        <pubDate>Sun, 20 Dec 2026 09:00:00 +0530</pubDate>
      </item>
    </channel></rss>"""

    class Session:
        def get(self, url, **kwargs):
            if "RssMain.aspx" in url:
                return FakeResponse(xml, url=url, content_type="application/rss+xml")
            if "PressReleasePage.aspx" in url:
                html = (
                    "<html><head><title>PM-KISAN 25th Instalment Announcement</title></head><body>"
                    "<h1>PM-KISAN 25th Instalment</h1>"
                    "<p>The Government will release the 25th instalment of PM-KISAN on "
                    "15 January 2027. Eligible farmers should check official status.</p>"
                    "</body></html>"
                )
                return FakeResponse(html, url=url)
            raise AssertionError(url)

    state_path, queue_path = tmp_path / "state.json", tmp_path / "queue.json"
    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=Session()
    )
    assert result["sources_total"] == 2
    assert result["review_candidates"] == 1
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    candidate = queue["items"][0]
    assert candidate["change_type"] == "new_pmkisan_instalment_event"
    assert candidate["event_candidates"][0]["instalment"] == 25
    assert candidate["source_url"].startswith("https://www.pib.gov.in/PressReleasePage")



def test_registry_action_and_beneficiary_status_links_reach_hindi_draft():
    draft = build_hindi_draft(
        "प्रधानमंत्री किसान सम्मान निधि",
        "https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999",
        {"dates_found": [], "amounts_found": []},
        [{"instalment": 25, "event_type": "upcoming", "event_date": "2027-01-15",
          "source_url": "https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999",
          "title": "PM-KISAN instalment"}],
        beneficiary_status_url="https://pmkisan.gov.in/beneficiarystatus_new.aspx",
        beneficiary_status_label_hi="किस्त / लाभार्थी स्थिति देखें",
    )
    assert "https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999" in draft
    assert "https://pmkisan.gov.in/beneficiarystatus_new.aspx" in draft
    assert "किस्त / लाभार्थी स्थिति देखें" in draft


def test_registry_sources_propagate_official_action_link_metadata(tmp_path):
    registry = {
        "schemes": [{
            "id": "pm-kisan",
            "name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "scheme_info_url": "https://pmkisan.gov.in/",
            "application_or_service_url": "https://pmkisan.gov.in/beneficiarystatus_new.aspx",
            "action_label_hi": "किस्त की स्थिति देखें",
            "beneficiary_status_url": "https://pmkisan.gov.in/beneficiarystatus_new.aspx",
            "beneficiary_status_label_hi": "लाभार्थी स्थिति देखें",
            "sources": ["https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999"],
        }],
        "discovery_sources": [],
    }
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(registry, ensure_ascii=False), encoding="utf-8")
    sources = collect_registry_sources(path)
    pmkisan_source = next(s for s in sources if s["url"] == "https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999")
    assert pmkisan_source["action_url"] == "https://pmkisan.gov.in/beneficiarystatus_new.aspx"
    assert pmkisan_source["beneficiary_status_url"] == "https://pmkisan.gov.in/beneficiarystatus_new.aspx"



def test_pmkisan_rss_feed_rejects_unrelated_pib_press_releases():
    source = {"scheme_id": "pm-kisan"}
    assert extractor._feed_entry_matches_scheme(source, {
        "label": "PM-KISAN 25th instalment announcement",
        "description": "Government to release the 25th instalment of PM-KISAN.",
    })
    assert not extractor._feed_entry_matches_scheme(source, {
        "label": "Prime Minister greets citizens on Gita Jayanti",
        "description": "The Prime Minister greeted the citizens on the occasion.",
    })


def test_review_queue_deduplicates_same_notice_url(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example", "name_hi": "उदाहरण योजना",
            "scheme_info_url": "https://scheme.gov.in/press-releases"
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "state.json"
    queue_path = tmp_path / "queue.json"
    source_url = "https://scheme.gov.in/press-releases"

    # Seed an old duplicate candidate pair for the same notice URL.
    queue_path.write_text(json.dumps({
        "schema_version": 1,
        "items": [
            {"candidate_id": "old-1", "scheme_id": "example", "source_url": source_url,
             "title": "पुरानी सूचना", "facts": {"evidence_snippets": ["Government press release contains scheme application details."]}, "detected_at": "2026-12-19T00:00:00+00:00"},
            {"candidate_id": "old-2", "scheme_id": "example", "source_url": source_url,
             "title": "पुराना डुप्लिकेट", "facts": {"evidence_snippets": ["Government press release contains scheme application details."]}, "detected_at": "2026-12-19T00:00:00+00:00"},
        ],
    }, ensure_ascii=False), encoding="utf-8")

    class Session:
        def get(self, url, **kwargs):
            return FakeResponse(
                "<html><title>सरकारी प्रेस विज्ञप्ति</title><body>"
                "<p>Government press release and scheme notification with sufficient readable text.</p>"
                "</body></html>",
                url=url,
            )

    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=Session()
    )
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    same_url = [x for x in queue["items"] if x.get("source_url") == source_url]
    assert len(same_url) == 1
    assert result["review_candidates"] == 1



def test_existing_review_candidates_receive_new_official_action_link_metadata(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "pm-kisan",
            "name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "scheme_info_url": "https://pmkisan.gov.in/",
            "application_or_service_url": "https://pmkisan.gov.in/beneficiarystatus_new.aspx",
            "action_label_hi": "किस्त की स्थिति देखें",
            "beneficiary_status_url": "https://pmkisan.gov.in/beneficiarystatus_new.aspx",
            "beneficiary_status_label_hi": "किस्त / लाभार्थी स्थिति देखें",
            "sources": [],
        }],
        "discovery_sources": [],
    }, ensure_ascii=False), encoding="utf-8")
    queue_path = tmp_path / "queue.json"
    queue_path.write_text(json.dumps({
        "schema_version": 1,
        "items": [{
            "candidate_id": "existing-event",
            "scheme_id": "pm-kisan",
            "scheme_name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "source_url": "https://www.pib.gov.in/PressReleasePage.aspx?PRID=99999",
            "title": "25वीं किस्त",
            "event_candidates": [{"instalment": 25, "event_type": "upcoming"}],
            "draft_telegram_hi": "PM-KISAN घोषणा",
            "detected_at": "2026-12-20T00:00:00+00:00",
        }],
    }, ensure_ascii=False), encoding="utf-8")

    class Session:
        def get(self, url, **kwargs):
            return FakeResponse(
                "<html><title>PM-KISAN</title><body><p>Official PM-KISAN scheme information and beneficiary service details.</p></body></html>",
                url=url,
            )

    result = scan_registry(
        registry_path=registry_path,
        state_path=tmp_path / "state.json",
        queue_path=queue_path,
        session=Session(),
    )
    updated_queue = json.loads(queue_path.read_text(encoding="utf-8"))
    candidate = next(item for item in updated_queue["items"] if item["candidate_id"] == "existing-event")
    assert result["review_candidates"] == 1
    assert candidate["beneficiary_status_url"] == "https://pmkisan.gov.in/beneficiarystatus_new.aspx"
    assert candidate["beneficiary_status_url"] in candidate["draft_telegram_hi"]



def test_changed_press_release_landing_page_without_relevant_evidence_is_not_queued(tmp_path):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example", "name_hi": "उदाहरण योजना",
            "scheme_info_url": "https://scheme.gov.in/press-releases"
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path, queue_path = tmp_path / "state.json", tmp_path / "queue.json"

    class Session:
        def __init__(self):
            self.html = (
                "<html><title>Press Releases</title><body>"
                "<p>Department archive and navigation for public information and general help.</p>"
                "</body></html>"
            )
        def get(self, url, **kwargs):
            return FakeResponse(self.html, url=url)

    session = Session()
    scan_registry(registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session)
    session.html += "<p>Latest page section updated with more archive links and navigation content.</p>"
    result = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session
    )
    queue = json.loads(queue_path.read_text(encoding="utf-8"))
    assert result["changed_sources"] == 1
    assert result["review_candidates"] == 0
    assert queue["items"] == []



def test_scanned_pdf_uses_bounded_hindi_english_ocr(monkeypatch):
    import fitz

    # A valid one-page PDF with no selectable text exercises the OCR path.
    pdf = fitz.open()
    pdf.new_page(width=300, height=200)
    raw = pdf.tobytes()
    pdf.close()

    seen = {}

    def fake_ocr(image, **kwargs):
        seen["lang"] = kwargs.get("lang")
        seen["config"] = kwargs.get("config")
        return "पात्र किसानों को योजना का लाभ मिलेगा। आवेदन की अंतिम तारीख 30 जनवरी 2027 है।"

    monkeypatch.setattr(extractor.pytesseract, "image_to_string", fake_ocr)
    title, text, headings, ocr_used = extractor._extract_pdf(raw)

    assert ocr_used is True
    assert "पात्र किसानों" in text
    assert "30 जनवरी 2027" in text
    assert seen["lang"] == "hin+eng"
    assert seen["config"] == "--psm 6"
    assert headings == []


def test_pdf_with_selectable_text_does_not_need_ocr(monkeypatch):
    import fitz

    pdf = fitz.open()
    page = pdf.new_page(width=300, height=200)
    page.insert_text((30, 60), "Government scheme notice with selectable application date 30 January 2027")
    raw = pdf.tobytes()
    pdf.close()

    def forbidden_ocr(*args, **kwargs):
        raise AssertionError("OCR must not run when the PDF already has readable text")

    monkeypatch.setattr(extractor.pytesseract, "image_to_string", forbidden_ocr)
    title, text, headings, ocr_used = extractor._extract_pdf(raw)

    assert ocr_used is False
    assert "Government scheme notice" in text
    assert headings == []



def test_ignores_static_images_even_when_path_contains_gazette_keyword():
    assert extractor._resource_kind("e-Gazette banner", "https://static.pib.gov.in/WriteReadData/RelatedLink/Images/e-gazette_0.png") is None
    assert extractor._resource_kind("Press release logo", "https://example.gov.in/assets/logo.svg") is None


def test_pib_article_must_match_assigned_scheme_before_becoming_candidate():
    source = {
        "url": "https://pib.gov.in/ViewRss.aspx?lang=1&reg=48",
        "scheme_id": "pm-kisan",
        "resource_type": "official_notice",
    }
    unrelated = {
        "title": "प्रधानमंत्री ने गुजरात की दुर्घटना पर शोक व्यक्त किया",
        "text": "पीएम राष्ट्रीय राहत कोष से मृतकों के परिजनों को सहायता राशि दी जाएगी।",
        "headings": [],
    }
    relevant = {
        "title": "PM-KISAN 25th instalment announcement",
        "text": "The Government will release the 25th instalment of PM-KISAN.",
        "headings": [],
    }
    assert extractor._is_notice_candidate(source, unrelated, []) is False
    assert extractor._is_notice_candidate(source, relevant, []) is True


def test_cross_scheme_pib_links_are_filtered_before_fetch():
    source = {"scheme_id": "pm-kisan"}
    assert extractor._resource_matches_scheme(
        source,
        {"label": "प्रधानमंत्री ने दुर्घटना में मृत लोगों के लिए सहायता घोषित की"},
        "https://pib.gov.in/PressReleaseIframePage.aspx?PRID=2352179",
    ) is False
    assert extractor._resource_matches_scheme(
        source,
        {"label": "PM-KISAN 25th instalment announcement"},
        "https://pib.gov.in/PressReleaseIframePage.aspx?PRID=9999999",
    ) is True
    assert extractor._resource_matches_scheme(
        {"scheme_id": "discovery"},
        {"label": "राष्ट्रीय प्रेस विज्ञप्ति"},
        "https://pib.gov.in/PressReleaseIframePage.aspx?PRID=123",
    ) is True


def test_utf8_hindi_is_not_misdecoded_when_requests_defaults_to_latin1():
    class Response:
        content = "<html><title>लाड़ली बहना योजना</title><body>आवेदन की अंतिम तारीख 30 जनवरी 2027 है।</body></html>".encode("utf-8")
        url = "https://scheme.gov.in/"
        headers = {"Content-Type": "text/html"}
        encoding = "ISO-8859-1"
        apparent_encoding = "ISO-8859-1"

        def raise_for_status(self):
            return None

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    parsed = fetch_source(
        "https://scheme.gov.in/",
        session=Session(),
        allow_reader_fallback=False,
    )
    assert "लाड़ली बहना योजना" in parsed["title"]
    assert "आवेदन की अंतिम तारीख" in parsed["text"]


def test_hindi_draft_does_not_repeat_same_action_and_status_link():
    url = "https://pmkisan.gov.in/beneficiarystatus_new.aspx"
    draft = build_hindi_draft(
        "प्रधानमंत्री किसान सम्मान निधि",
        "https://pmkisan.gov.in/",
        {"evidence_snippets": ["किसानों के लिए आधिकारिक जानकारी उपलब्ध है।"]},
        [],
        action_url=url,
        action_label_hi="किस्त / लाभार्थी स्थिति देखें",
        beneficiary_status_url=url,
        beneficiary_status_label_hi="अपनी किस्त और लाभार्थी स्थिति देखें",
    )
    assert draft.count(url) == 1



def test_same_linked_notice_is_fetched_only_once_from_multiple_parent_pages(tmp_path, monkeypatch):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example",
            "name_hi": "उदाहरण योजना",
            "scheme_info_url": "https://scheme.gov.in/page-a",
            "sources": ["https://scheme.gov.in/page-b"],
        }],
        "discovery_sources": [],
    }, ensure_ascii=False), encoding="utf-8")
    calls = []

    class InvalidPdfResponse:
        url = "https://scheme.gov.in/notices/shared.pdf"
        headers = {"Content-Type": "application/pdf"}
        encoding = "utf-8"
        content = b"not-a-real-pdf"
        text = ""

        def raise_for_status(self):
            return None

    class Session:
        def get(self, url, **kwargs):
            calls.append(url)
            if url.endswith("/page-a") or url.endswith("/page-b"):
                return FakeResponse(
                    "<html><title>Scheme information</title><body><p>Official scheme information with enough readable text for the source scanner to establish a baseline.</p>"
                    "<a href='/notices/shared.pdf'>सरकारी नोटिस डाउनलोड करें</a></body></html>",
                    url=url,
                )
            if url == "https://scheme.gov.in/notices/shared.pdf":
                return InvalidPdfResponse()
            raise AssertionError(f"Unexpected URL: {url}")

    real_fetch = extractor.fetch_source

    def no_proxy_fetch(url, *, session=requests):
        return real_fetch(url, session=session, allow_reader_fallback=False)

    monkeypatch.setattr(extractor, "fetch_source", no_proxy_fetch)
    result = scan_registry(
        registry_path=registry_path,
        state_path=tmp_path / "state.json",
        queue_path=tmp_path / "queue.json",
        session=Session(),
    )
    assert result["sources_total"] == 3
    assert calls.count("https://scheme.gov.in/notices/shared.pdf") == 1

def test_source_scan_queues_explicit_application_deadline_for_automatic_alert(tmp_path, monkeypatch):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(json.dumps({
        "schemes": [{
            "id": "example-scheme",
            "name_hi": "किसान सहायता योजना",
            "scheme_info_url": "https://scheme.gov.in/notices/application-window",
            "sources": []
        }],
        "discovery_sources": []
    }, ensure_ascii=False), encoding="utf-8")
    state_path = tmp_path / "source-state.json"
    queue_path = tmp_path / "review-queue.json"
    event_state_path = tmp_path / "date-event-state.json"
    monkeypatch.setattr(extractor, "SCHEME_EVENT_STATE_PATH", event_state_path)

    class Session:
        def __init__(self):
            self.html = (
                "<html><title>योजना जानकारी</title><body>"
                "<p>Official scheme application information is available for eligible farmers. "
                "Please use the department portal for scheme details.</p>"
                "</body></html>"
            )
        def get(self, url, **kwargs):
            return FakeResponse(self.html, url=url)

    session = Session()
    first = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session
    )
    assert first["scheme_date_events_queued"] == 0

    session.html = (
        "<html><title>Application deadline notification</title><body>"
        "<h1>किसान सहायता योजना</h1>"
        "<p>The last date to apply for the farmer support scheme is 31 December 2099.</p>"
        "</body></html>"
    )
    second = scan_registry(
        registry_path=registry_path, state_path=state_path, queue_path=queue_path, session=session
    )
    assert second["scheme_date_events_queued"] == 1
    event_state = json.loads(event_state_path.read_text(encoding="utf-8"))
    assert len(event_state["outbox"]) == 1
    event = next(iter(event_state["events"].values()))
    assert event["event_type"] == "application_deadline"
    assert event["event_date"] == "2099-12-31"

    review_queue = json.loads(queue_path.read_text(encoding="utf-8"))
    candidate = review_queue["items"][0]
    assert candidate["change_type"] == "new_scheme_date_event"
    assert candidate["date_event_candidates"][0]["event_date"] == "2099-12-31"

