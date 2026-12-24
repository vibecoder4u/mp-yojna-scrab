from pmkisan_instalment_monitor import (
    detect_instalment_events,
    extract_event_date,
    extract_explicit_date,
    format_hindi_alert,
    is_official_url,
    load_state,
    parse_feed,
    publish_pending,
    queue_new_events,
    run,
    save_state,
    scan_official_sources,
)

PIB = "https://www.pib.gov.in/PressReleasePage.aspx?PRID=9999999"


def test_detects_new_future_instalment_and_date():
    title = "Prime Minister to Release 25th Instalment of PM-KISAN on 15 January 2027"
    body = "The Government will release the 25th instalment of PM-KISAN on 15 January 2027."
    events = detect_instalment_events(title, body, PIB)
    assert len(events) == 1
    assert events[0]["instalment"] == 25
    assert events[0]["event_type"] == "upcoming"
    assert events[0]["event_date"] == "2027-01-15"


def test_detects_released_instalment():
    events = detect_instalment_events(
        "24th Instalment of PM-KISAN",
        "The Government has released the 24th instalment of PM-KISAN on 30 October 2026.",
        PIB,
    )
    assert [(e["instalment"], e["event_type"], e["event_date"]) for e in events] == [
        (24, "released", "2026-10-30")
    ]


def test_detects_hindi_announcement():
    events = detect_instalment_events(
        "पीएम-किसान की 25वीं किस्त",
        "प्रधानमंत्री किसान सम्मान निधि की 25वीं किस्त 15 जनवरी 2027 को जारी की जाएगी।",
        PIB,
    )
    assert len(events) == 1
    assert events[0]["instalment"] == 25
    assert events[0]["event_type"] == "upcoming"
    assert events[0]["event_date"] == "2027-01-15"


def test_posted_on_date_is_not_mistaken_for_instalment_release_date():
    context = "25th Instalment of PM-KISAN Posted On: 10 January 2027. The instalment will be released soon."
    assert extract_event_date(context) is None


def test_event_date_is_extracted_only_when_tied_to_release_wording():
    assert extract_event_date(
        "The Government will release the 25th instalment on 15 January 2027."
    ) == "2027-01-15"
    assert extract_event_date(
        "The Government will release the 25th instalment on 15th January 2027."
    ) == "2027-01-15"
    assert extract_event_date(
        "25वीं किस्त 15 जनवरी 2027 को जारी की जाएगी।"
    ) == "2027-01-15"


def test_does_not_treat_historical_cumulative_count_as_new_announcement():
    body = "PM-KISAN has distributed money through 24 instalments since its launch."
    assert detect_instalment_events("PM-KISAN scheme overview", body, PIB) == []


def test_ignores_non_official_sources():
    assert not is_official_url("https://example.com/pm-kisan-25th-instalment")
    assert detect_instalment_events(
        "25th instalment of PM-KISAN released",
        "PM-KISAN 25th instalment released.",
        "https://example.com/fake",
    ) == []


def test_extracts_date_formats_and_rejects_impossible_date():
    assert extract_explicit_date("on 30 October 2026") == "2026-10-30"
    assert extract_explicit_date("on October 30, 2026") == "2026-10-30"
    assert extract_explicit_date("on 30th October 2026") == "2026-10-30"
    assert extract_explicit_date("on 30/10/2026") == "2026-10-30"
    assert extract_explicit_date("on 31/02/2026") is None


def test_parses_rss_entries_and_follows_official_pib_article():
    xml = """<?xml version='1.0'?><rss><channel><item>
      <title>PM to Release 25th Instalment of PM-KISAN</title>
      <description>Government to release the 25th instalment.</description>
      <link>https://www.pib.gov.in/PressReleasePage.aspx?PRID=9999999</link>
      <pubDate>Sun, 20 Dec 2026 09:00:00 +0530</pubDate>
    </item></channel></rss>"""
    items = parse_feed(xml)
    assert parse_feed("\\ufeff" + xml) == items
    assert parse_feed("ï»¿" + xml) == items
    assert len(items) == 1
    assert items[0]["title"].startswith("PM to Release 25th")

    class FakeResponse:
        def __init__(self, text):
            self.text = text

        def raise_for_status(self):
            return None

    class FakeSession:
        def get(self, url, **kwargs):
            if "ViewRss.aspx" in url:
                return FakeResponse("<html>PIB RSS directory</html>")
            if url in {"https://pmkisan.gov.in/", "https://www.pmkisan.gov.in/"}:
                return FakeResponse("<html>PM-KISAN portal, last instalment 24th released.</html>")
            if "pib.gov.in/RssMain" in url:
                return FakeResponse(xml)
            if url == "https://www.pib.gov.in/PressReleasePage.aspx?PRID=9999999":
                return FakeResponse(
                    "<html>The Government will release the 25th instalment "
                    "of PM-KISAN on 15 January 2027.</html>"
                )
            raise AssertionError(f"Unexpected URL: {url}")

    events, sources = scan_official_sources(session=FakeSession())
    assert len(sources) == 2
    assert any(e["instalment"] == 25 and e["event_type"] == "upcoming" for e in events)


def test_baseline_24_blocks_old_release_but_allows_25th_notice(tmp_path):
    state_path = tmp_path / "state.json"
    state = {
        "schema_version": 1,
        "latest_confirmed_instalment": 24,
        "events": {},
        "outbox": [],
    }
    save_state(state, state_path)
    old = detect_instalment_events(
        "24th Instalment of PM-KISAN",
        "The 24th instalment has been released.",
        PIB,
    )
    new = detect_instalment_events(
        "25th Instalment of PM-KISAN",
        "The 25th instalment will be released on 15 January 2027.",
        PIB,
    )
    assert queue_new_events(state, old + new, "2026-12-20T00:00:00+00:00") == 1
    assert len(state["outbox"]) == 1
    assert state["outbox"][0]["event_key"] == "25:upcoming"
    save_state(state, state_path)
    assert load_state(state_path)["events"]["25:upcoming"]["notification_status"] == "pending"


def test_duplicate_scans_do_not_queue_same_alert_twice():
    state = {"schema_version": 1, "latest_confirmed_instalment": 24, "events": {}, "outbox": []}
    event = {
        "instalment": 25,
        "event_type": "upcoming",
        "event_date": "2027-01-15",
        "source_url": PIB,
        "title": "25th PM-KISAN",
    }
    assert queue_new_events(state, [event], "a") == 1
    assert queue_new_events(state, [event], "b") == 0
    assert len(state["outbox"]) == 1


def test_release_after_announcement_creates_separate_status_alert():
    state = {"schema_version": 1, "latest_confirmed_instalment": 24, "events": {}, "outbox": []}
    upcoming = {
        "instalment": 25, "event_type": "upcoming",
        "event_date": "2027-01-15", "source_url": PIB,
    }
    released = {
        "instalment": 25, "event_type": "released",
        "event_date": "2027-01-15", "source_url": PIB,
    }
    assert queue_new_events(state, [upcoming], "a") == 1
    assert queue_new_events(state, [released], "b") == 1
    assert state["latest_confirmed_instalment"] == 25
    assert len(state["outbox"]) == 2


def test_alert_text_distinguishes_announcement_from_payment():
    upcoming = {
        "instalment": 25,
        "event_type": "upcoming",
        "event_date": "2027-01-15",
        "source_url": PIB,
        "title": "Official PIB",
    }
    text = format_hindi_alert(upcoming)
    assert "घोषणा" in text
    assert "भुगतान पूरा होने की पुष्टि न समझें" in text


def test_one_slow_or_failed_pmkisan_alert_does_not_block_others(tmp_path):
    from threading import Event, Lock

    path = tmp_path / "state.json"
    state = {
        "schema_version": 1,
        "latest_confirmed_instalment": 24,
        "events": {},
        "outbox": [],
    }
    events = [
        {
            "instalment": number,
            "event_type": "upcoming",
            "event_date": "2027-01-15",
            "source_url": PIB,
            "title": title,
        }
        for number, title in (
            (25, "slow alert"),
            (26, "fast alert"),
            (27, "failing alert"),
        )
    ]
    assert queue_new_events(state, events, "2026-12-24T00:00:00+00:00") == 3
    save_state(state, path)

    slow_started = Event()
    fast_finished = Event()
    calls_lock = Lock()

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True, "result": {"message_id": 99}}

    class Session:
        def __init__(self):
            self.calls = 0

        def post(self, url, *, data, timeout):
            with calls_lock:
                self.calls += 1
            message = data["text"]
            if "slow alert" in message:
                slow_started.set()
                assert fast_finished.wait(1), "fast alert was blocked behind slow alert"
            elif "failing alert" in message:
                assert slow_started.wait(1)
                raise RuntimeError("simulated Telegram failure")
            else:
                assert slow_started.wait(1)
                fast_finished.set()
            return Response()

    session = Session()
    result = publish_pending(state, path, "token", "@channel", session=session)

    assert session.calls == 3
    assert result["sent"] == 2
    assert result["uncertain"] == 1
    assert {entry["status"] for entry in load_state(path)["outbox"]} == {"sent", "uncertain"}


def test_run_entrypoint_persists_scan_result_without_sending(tmp_path, monkeypatch):
    import pmkisan_instalment_monitor as monitor

    path = tmp_path / "monitor-state.json"
    save_state(
        {
            "schema_version": 1,
            "latest_confirmed_instalment": 24,
            "events": {},
            "outbox": [],
        },
        path,
    )
    expected_sources = [
        "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3",
        "WARNING: PM-KISAN portal TLS fetch failed",
    ]

    monkeypatch.setattr(
        monitor,
        "scan_official_sources",
        lambda session: ([], expected_sources),
    )

    # One official source succeeded; a second-source warning is partial
    # coverage, not a total scan failure.
    assert run(state_path=path, send=False) == 0
    assert load_state(path)["last_sources"] == expected_sources
