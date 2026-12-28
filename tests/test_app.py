import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from fastapi.testclient import TestClient
import app as service

def setup_function():
    service.DB_PATH = __import__("pathlib").Path("data/test_mp_yojana.db")
    if service.DB_PATH.exists():
        service.DB_PATH.unlink()

client = TestClient(service.app)

def payload(**overrides):
    data = {
        "name": "परीक्षण योजना",
        "official_source_url": "https://example.gov.in/scheme",
        "application_url": "https://example.gov.in/apply",
        "application_link_label": "सरकारी आवेदन की जानकारी",
        "application_process": "आवेदन की प्रक्रिया सरकारी पोर्टल पर देखें।",
        "source_reference_text": "सरकारी सूचना में योजना की पात्रता और आवेदन प्रक्रिया का विवरण दिया गया है।",
        "source_checked_on": "2026-12-20",
        "purpose": "किसानों के लिए",
    }
    data.update(overrides)
    return data

def test_health():
    assert client.get("/health").json()["ok"] is True

def test_create_and_generate_posts_without_inventing_unknown_facts():
    r = client.post("/api/schemes", json=payload())
    assert r.status_code == 200
    scheme_id = r.json()["id"]
    posts = client.get(f"/api/schemes/{scheme_id}/posts").json()
    assert "परीक्षण योजना" in posts["telegram"]
    assert "अभी दर्ज नहीं है" in posts["telegram"]
    assert "https://example.gov.in/scheme" in posts["whatsapp"]

def test_rejects_invalid_date():
    r = client.post("/api/schemes", json=payload(opening_date="20/12/2026"))
    assert r.status_code == 422

def test_rejects_closing_before_opening():
    r = client.post("/api/schemes", json=payload(opening_date="2026-12-21", closing_date="2026-12-20"))
    assert r.status_code == 422

def test_approval_requires_source_check_date():
    r = client.post("/api/schemes", json=payload(source_checked_on=""))
    scheme_id = r.json()["id"]
    approved = client.post(f"/api/schemes/{scheme_id}/approve")
    assert approved.status_code == 409

def test_unapproved_scheme_cannot_publish():
    r = client.post("/api/schemes", json=payload())
    result = client.post(f"/api/schemes/{r.json()['id']}/publish")
    assert result.status_code == 503 or result.status_code == 409


def test_approval_rejects_english_copy():
    r = client.post("/api/schemes", json=payload(benefit="Financial support for farmers"))
    approved = client.post(f"/api/schemes/{r.json()['id']}/approve")
    assert approved.status_code == 409
    assert "सरल हिंदी" in approved.json()["detail"]


def test_approval_requires_direct_https_action_link():
    r = client.post("/api/schemes", json=payload(application_url=""))
    scheme_id = r.json()["id"]
    approved = client.post(f"/api/schemes/{scheme_id}/approve")
    assert approved.status_code == 409


def test_approved_scheme_publishes_once_and_blocks_duplicate(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@test-channel")
    calls = []

    class FakeResponse:
        ok = True
        text = ""

        def json(self):
            return {"ok": True, "result": {"message_id": 9876}}

    def fake_post(url, json, timeout):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr(service.requests, "post", fake_post)

    created = client.post("/api/schemes", json=payload())
    scheme_id = created.json()["id"]
    approved = client.post(f"/api/schemes/{scheme_id}/approve")
    assert approved.status_code == 200

    first = client.post(f"/api/schemes/{scheme_id}/publish")
    assert first.status_code == 200
    assert first.json()["message_id"] == "9876"

    duplicate = client.post(f"/api/schemes/{scheme_id}/publish")
    assert duplicate.status_code == 409
    assert "already been published" in duplicate.json()["detail"]
    assert len(calls) == 1
    assert calls[0]["json"]["chat_id"] == "@test-channel"
    assert "कौन पात्र हो सकता है?" in calls[0]["json"]["text"]


def test_publish_rejects_unapproved_even_with_telegram_configured(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@test-channel")
    created = client.post("/api/schemes", json=payload())
    scheme_id = created.json()["id"]
    result = client.post(f"/api/schemes/{scheme_id}/publish")
    assert result.status_code == 409


def test_source_candidates_are_listed_from_extractor_queue(tmp_path, monkeypatch):
    queue_path = tmp_path / "source_review_queue.json"
    monkeypatch.setattr(service, "SOURCE_QUEUE_PATH", queue_path)
    queue_path.write_text(__import__("json").dumps({
        "schema_version": 1,
        "items": [{
            "candidate_id": "a" * 64,
            "scheme_name_hi": "प्रधानमंत्री किसान सम्मान निधि",
            "title": "किस्त की सूचना",
            "source_url": "https://pmkisan.gov.in/",
            "retrieval_method": "direct",
            "draft_telegram_hi": "यह समीक्षा-मसौदा है।"
        }]
    }, ensure_ascii=False), encoding="utf-8")
    result = client.get("/api/source-candidates")
    assert result.status_code == 200
    assert result.json()[0]["candidate_id"] == "a" * 64
    assert result.json()[0]["local_publication_status"] == "not_published"


def test_source_candidate_publish_requires_human_source_confirmation(tmp_path, monkeypatch):
    queue_path = tmp_path / "source_review_queue.json"
    monkeypatch.setattr(service, "SOURCE_QUEUE_PATH", queue_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@test-channel")
    candidate_id = "b" * 64
    queue_path.write_text(__import__("json").dumps({
        "schema_version": 1,
        "items": [{
            "candidate_id": candidate_id,
            "source_url": "https://pmkisan.gov.in/",
            "draft_telegram_hi": "नया सरकारी अपडेट"
        }]
    }, ensure_ascii=False), encoding="utf-8")
    result = client.post(
        f"/api/source-candidates/{candidate_id}/publish",
        json={"telegram_text": "नया सरकारी अपडेट https://pmkisan.gov.in/", "confirmed_official_source": False},
    )
    assert result.status_code == 409


def test_reviewed_source_candidate_publishes_once(monkeypatch, tmp_path):
    queue_path = tmp_path / "source_review_queue.json"
    monkeypatch.setattr(service, "SOURCE_QUEUE_PATH", queue_path)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "@test-channel")
    candidate_id = "c" * 64
    queue_path.write_text(__import__("json").dumps({
        "schema_version": 1,
        "items": [{
            "candidate_id": candidate_id,
            "scheme_name_hi": "PM-KISAN",
            "source_url": "https://pmkisan.gov.in/",
            "retrieval_method": "reader_proxy",
            "draft_telegram_hi": "किस्त की सूचना"
        }]
    }, ensure_ascii=False), encoding="utf-8")
    calls = []

    class FakeResponse:
        ok = True
        text = ""
        def json(self):
            return {"ok": True, "result": {"message_id": 1234}}

    def fake_post(url, json, timeout):
        calls.append(json)
        return FakeResponse()

    monkeypatch.setattr(service.requests, "post", fake_post)
    text = "PM-KISAN की सरकारी सूचना देखें: https://pmkisan.gov.in/"
    first = client.post(
        f"/api/source-candidates/{candidate_id}/publish",
        json={"telegram_text": text, "confirmed_official_source": True},
    )
    assert first.status_code == 200
    assert first.json()["message_id"] == "1234"
    duplicate = client.post(
        f"/api/source-candidates/{candidate_id}/publish",
        json={"telegram_text": text, "confirmed_official_source": True},
    )
    assert duplicate.status_code == 409
    assert len(calls) == 1



def test_source_health_reports_scan_summary_and_failed_sources(tmp_path, monkeypatch):
    state_path = tmp_path / "source_monitor_state.json"
    monkeypatch.setattr(service, "SOURCE_STATE_PATH", state_path)
    state_path.write_text(__import__("json").dumps({
        "last_scan_at": datetime.now(timezone.utc).isoformat(),
        "last_scan_summary": {
            "sources_total": 73,
            "sources_ok": 58,
            "sources_failed": 15,
            "changed_sources": 7,
            "review_candidates": 3,
            "pdf_ocr_sources": 2,
        },
        "last_source_log": [
            {
                "scheme_id": "pm-kisan",
                "url": "https://pmkisan.gov.in/",
                "status": "fetch_failed",
                "error": "TLS certificate validation failed",
            },
            {
                "scheme_id": "other",
                "url": "https://example.com/fake",
                "status": "fetch_failed",
                "error": "must not be exposed as a government source",
            },
        ],
    }), encoding="utf-8")

    result = client.get("/api/source-health")
    assert result.status_code == 200
    body = result.json()
    assert body["status"] == "partial"
    assert body["summary"]["sources_ok"] == 58
    assert body["summary"]["pdf_ocr_sources"] == 2
    assert len(body["fetch_failures"]) == 1
    assert body["fetch_failures"][0]["url"] == "https://pmkisan.gov.in/"


def test_source_health_handles_no_scan_yet(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SOURCE_STATE_PATH", tmp_path / "missing.json")
    result = client.get("/api/source-health")
    assert result.status_code == 200
    assert result.json()["available"] is False
    assert result.json()["status"] == "not_run"



def test_source_health_flags_a_scan_older_than_36_hours(tmp_path, monkeypatch):
    state_path = tmp_path / "source_monitor_state.json"
    monkeypatch.setattr(service, "SOURCE_STATE_PATH", state_path)
    state_path.write_text(__import__("json").dumps({
        "last_scan_at": "2020-01-01T00:00:00+00:00",
        "last_scan_summary": {"sources_total": 10, "sources_ok": 10, "sources_failed": 0},
        "last_source_log": [],
    }), encoding="utf-8")
    result = client.get("/api/source-health")
    assert result.status_code == 200
    assert result.json()["status"] == "stale"



def test_source_health_uses_current_review_queue_count(tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    queue_path = tmp_path / "queue.json"
    monkeypatch.setattr(service, "SOURCE_STATE_PATH", state_path)
    monkeypatch.setattr(service, "SOURCE_QUEUE_PATH", queue_path)
    state_path.write_text(__import__("json").dumps({
        "last_scan_at": "2026-12-23T12:00:00+00:00",
        "last_scan_summary": {
            "sources_total": 10,
            "sources_ok": 10,
            "sources_failed": 0,
            "review_candidates": 3,
        },
        "last_source_log": [],
    }), encoding="utf-8")
    queue_path.write_text(__import__("json").dumps({"items": []}), encoding="utf-8")

    result = client.get("/api/source-health")
    assert result.status_code == 200
    assert result.json()["summary"]["review_candidates"] == 0


def test_daily_content_endpoint_reports_no_batch_yet(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "DAILY_QUEUE_PATH", tmp_path / "missing_daily_queue.json")
    result = client.get("/api/daily-content")
    assert result.status_code == 200
    body = result.json()
    assert body["available"] is False
    assert body["minimum_posts"] == 10
    assert body["prepared_posts"] == 0


def test_daily_content_endpoint_returns_prepared_batch(tmp_path, monkeypatch):
    path = tmp_path / "daily_queue.json"
    monkeypatch.setattr(service, "DAILY_QUEUE_PATH", path)
    path.write_text(__import__("json").dumps({
        "batch_date": "2026-12-23",
        "timezone": "Asia/Kolkata",
        "minimum_posts": 10,
        "minimum_met": True,
        "fresh_approved_notices": 2,
        "evergreen_posts": 10,
        "items": [
            {"delivery_id": "abc123", "title": "योजना जानकारी", "telegram_text": "हिंदी पोस्ट"}
        ],
    }, ensure_ascii=False), encoding="utf-8")
    result = client.get("/api/daily-content")
    assert result.status_code == 200
    body = result.json()
    assert body["available"] is True
    assert body["prepared_posts"] == 1
    assert body["minimum_posts"] == 10
    assert body["items"][0]["delivery_id"] == "abc123"



def test_source_candidate_can_be_editorially_approved_for_daily_batch(tmp_path, monkeypatch):
    queue_path = tmp_path / "source_review_queue.json"
    monkeypatch.setattr(service, "SOURCE_QUEUE_PATH", queue_path)
    source = "https://dept.gov.in/notice"
    action = "https://dept.gov.in/service"
    queue_path.write_text(__import__("json").dumps({
        "schema_version": 1,
        "items": [{
            "candidate_id": "daily-approval",
            "scheme_id": "test-scheme",
            "source_url": source,
            "action_url": action,
            "draft_telegram_hi": "पुराना मसौदा",
        }],
    }, ensure_ascii=False), encoding="utf-8")
    checked_on = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    response = client.post(
        "/api/source-candidates/daily-approval/daily-approval",
        json={
            "telegram_text": f"यह जाँची हुई सरकारी सूचना है। सेवा देखें: {action} मूल सूचना: {source}",
            "editorially_checked_on": checked_on,
            "confirmed_official_source": True,
        },
    )
    assert response.status_code == 200
    saved = __import__("json").loads(queue_path.read_text(encoding="utf-8"))
    candidate = saved["items"][0]
    assert candidate["daily_publish_approved"] is True
    assert candidate["editorially_checked_on"] == checked_on
    assert source in candidate["draft_telegram_hi"]
    assert candidate["daily_approval_updated_at"]


def test_daily_approval_requires_source_confirmation_and_official_domain(tmp_path, monkeypatch):
    queue_path = tmp_path / "source_review_queue.json"
    monkeypatch.setattr(service, "SOURCE_QUEUE_PATH", queue_path)
    queue_path.write_text(__import__("json").dumps({
        "items": [{
            "candidate_id": "not-official",
            "source_url": "https://news.example.com/story",
            "draft_telegram_hi": "यह खबर https://news.example.com/story",
        }],
    }, ensure_ascii=False), encoding="utf-8")
    checked_on = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    unconfirmed = client.post(
        "/api/source-candidates/not-official/daily-approval",
        json={
            "telegram_text": "यह सरकारी सूचना है। https://news.example.com/story",
            "editorially_checked_on": checked_on,
            "confirmed_official_source": False,
        },
    )
    assert unconfirmed.status_code == 409
    untrusted = client.post(
        "/api/source-candidates/not-official/daily-approval",
        json={
            "telegram_text": "यह सरकारी सूचना है। https://news.example.com/story",
            "editorially_checked_on": checked_on,
            "confirmed_official_source": True,
        },
    )
    assert untrusted.status_code == 409


def test_daily_content_endpoint_counts_publication_statuses(tmp_path, monkeypatch):
    path = tmp_path / "daily_queue.json"
    monkeypatch.setattr(service, "DAILY_QUEUE_PATH", path)
    path.write_text(__import__("json").dumps({
        "batch_date": "2026-12-23",
        "minimum_posts": 10,
        "items": [
            {"delivery_id": "one", "status": "sent"},
            {"delivery_id": "two", "status": "ready"},
            {"delivery_id": "three", "status": "failed"},
            {"delivery_id": "four", "status": "blocked"},
        ],
    }), encoding="utf-8")
    response = client.get("/api/daily-content")
    assert response.status_code == 200
    body = response.json()
    assert body["prepared_posts"] == 3
    assert body["published_posts"] == 1
    assert body["ready_posts"] == 1
    assert body["failed_posts"] == 1
    assert body["minimum_published_met"] is False
