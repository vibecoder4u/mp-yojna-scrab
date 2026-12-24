from datetime import date

from scheme_event_alerts import (
    detect_scheme_date_events,
    format_hindi_alert,
    load_event_state,
    publish_pending,
    queue_detected_events,
    save_event_state,
)


def test_detects_explicit_application_deadline_and_formats_actual_date():
    events = detect_scheme_date_events(
        "example-scheme",
        "किसान सहायता योजना",
        "Application deadline notice",
        "The last date to apply for the scheme is 31 January 2027.",
        "https://dept.gov.in/notices/application-deadline",
        today=date(2026, 12, 24),
    )
    assert len(events) == 1
    assert events[0]["event_type"] == "application_deadline"
    assert events[0]["event_date"] == "2027-01-31"
    draft = format_hindi_alert(events[0])
    assert "31-01-2027" in draft
    assert "https://dept.gov.in/notices/application-deadline" in draft


def test_detects_opening_and_extended_deadline_events():
    opened = detect_scheme_date_events(
        "example", "योजना", "", "Applications for eligible farmers are open from 10 January 2027.",
        "https://dept.gov.in/apply", today=date(2026, 12, 24),
    )
    extended = detect_scheme_date_events(
        "example", "योजना", "", "The application deadline has been extended to 15 February 2027.",
        "https://dept.gov.in/notice", today=date(2026, 12, 24),
    )
    assert [(e["event_type"], e["event_date"]) for e in opened] == [
        ("application_open", "2027-01-10")
    ]
    assert [(e["event_type"], e["event_date"]) for e in extended] == [
        ("application_deadline_extended", "2027-02-15")
    ]


def test_detects_hindi_date_and_application_deadline():
    events = detect_scheme_date_events(
        "mp-scheme",
        "मध्यप्रदेश योजना",
        "आवेदन की अंतिम तारीख",
        "आवेदन की अंतिम तारीख ३० जनवरी २०२७ है।",
        "https://dept.mp.gov.in/notice",
        today=date(2026, 12, 24),
    )
    assert len(events) == 1
    assert events[0]["event_type"] == "application_deadline"
    assert events[0]["event_date"] == "2027-01-30"


def test_ignores_generic_dates_old_dates_proxy_and_discovery_sources():
    generic = detect_scheme_date_events(
        "scheme", "योजना", "", "The scheme was launched on 1 January 2027.",
        "https://dept.gov.in/page", today=date(2026, 12, 24),
    )
    old = detect_scheme_date_events(
        "scheme", "योजना", "", "The last date to apply was 1 January 2026.",
        "https://dept.gov.in/page", today=date(2026, 12, 24),
    )
    proxy = detect_scheme_date_events(
        "scheme", "योजना", "", "The last date to apply is 1 January 2027.",
        "https://dept.gov.in/page", retrieval_method="reader_proxy", today=date(2026, 12, 24),
    )
    discovery = detect_scheme_date_events(
        "discovery", "योजना", "", "The last date to apply is 1 January 2027.",
        "https://dept.gov.in/page", today=date(2026, 12, 24),
    )
    assert generic == []
    assert old == []
    assert proxy == []
    assert discovery == []


def test_event_queue_deduplicates_across_official_source_mirrors():
    state = {"schema_version": 1, "events": {}, "outbox": []}
    event = {
        "scheme_id": "scheme",
        "event_type": "application_deadline",
        "event_date": "2027-01-31",
        "source_url": "https://dept.gov.in/notice",
    }
    assert queue_detected_events(state, [event], "2026-12-24T00:00:00Z") == 1
    mirror = dict(event, source_url="https://dept.gov.in/another-notice")
    assert queue_detected_events(state, [mirror], "2026-12-25T00:00:00Z") == 0
    assert len(state["outbox"]) == 1


def test_publisher_marks_uncertain_delivery_and_never_retries_it(tmp_path):
    path = tmp_path / "events.json"
    state = {"schema_version": 1, "events": {}, "outbox": []}
    event = {
        "scheme_id": "scheme",
        "scheme_name_hi": "योजना",
        "event_type": "application_deadline",
        "event_date": "2027-01-31",
        "source_url": "https://dept.gov.in/notice",
    }
    queue_detected_events(state, [event], "2026-12-24T00:00:00Z")
    save_event_state(state, path)

    class Response:
        def raise_for_status(self):
            return None
        def json(self):
            return {"ok": True, "result": {"message_id": 12}}

    class Session:
        def __init__(self):
            self.calls = 0
        def post(self, *args, **kwargs):
            self.calls += 1
            raise TimeoutError("delivery timed out")

    session = Session()
    result = publish_pending(path, token="token", chat_id="@channel", session=session)
    saved = load_event_state(path)
    assert result["uncertain"] == 1
    assert saved["outbox"][0]["status"] == "uncertain"
    again = publish_pending(path, token="token", chat_id="@channel", session=session)
    assert again["uncertain"] == 0
    assert session.calls == 1
