import json
from datetime import date

import pytest
import requests

import daily_content_engine as engine


def scheme(index: int, checked: str = "2026-12-20") -> dict:
    return {
        "id": f"scheme-{index}",
        "name_hi": f"परीक्षण योजना {index}",
        "department_hi": "कृषि विभाग, मध्यप्रदेश शासन",
        "scheme_info_url": f"https://dept{index}.gov.in/scheme",
        "application_or_service_url": f"https://dept{index}.gov.in/service",
        "action_label_hi": "सरकारी सेवा देखें",
        "application_mode": "संबंधित ग्राम पंचायत या विभागीय कार्यालय से प्रक्रिया की पुष्टि करें।",
        "current_window_note_hi": "नई आवेदन अवधि की तारीख ताजा सरकारी सूचना से जाँचें।",
        "notes_hi": "यह योजना पात्र परिवारों के लिए सरकारी सहायता और सेवा संबंधी जानकारी देती है।",
        "sources": [f"https://dept{index}.gov.in/notice"],
        "source_checked_on": checked,
    }


def registry(count: int = 13) -> dict:
    return {"schemes": [scheme(i) for i in range(count)]}


def test_daily_batch_prepares_minimum_10_posts_from_distinct_scheme_topics():
    batch = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)

    assert batch["minimum_met"] is True
    assert batch["minimum_posts"] == 10
    assert batch["prepared_posts"] == 10
    assert batch["evergreen_posts"] == 10
    assert len({item["scheme_id"] for item in batch["items"]}) == 10
    assert all(item["source_url"] in item["telegram_text"] for item in batch["items"])
    assert all(item["action_url"] in item["telegram_text"] for item in batch["items"])


def test_daily_posts_rotate_between_three_editorial_angles():
    first = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)
    second = engine.build_daily_batch(registry(), batch_date="2026-12-24", min_posts=10)

    from collections import Counter

    first_types = Counter(item["content_type"] for item in first["items"])
    second_types = Counter(item["content_type"] for item in second["items"])
    assert len(first_types) == 3
    assert len(second_types) == 3
    assert first_types != second_types


def test_stale_or_future_verified_sources_are_not_used():
    data = {"schemes": [scheme(1, "2026-10-01"), scheme(2, "2026-12-25")]}
    batch = engine.build_daily_batch(data, batch_date="2026-12-23", min_posts=10)

    assert batch["prepared_posts"] == 0
    assert batch["minimum_met"] is False
    assert batch["shortfall"] == 10


def test_only_explicitly_approved_fresh_official_notices_are_counted():
    candidates = [
        {
            "candidate_id": "needs-review",
            "source_url": "https://dept.gov.in/notice",
            "draft_telegram_hi": "सूचना https://dept.gov.in/notice",
            "editorially_checked_on": "2026-12-22",
        },
        {
            "candidate_id": "approved",
            "daily_publish_approved": True,
            "source_url": "https://dept.gov.in/notice-2",
            "action_url": "https://dept.gov.in/status",
            "draft_telegram_hi": "अपडेट https://dept.gov.in/notice-2 सेवा https://dept.gov.in/status",
            "editorially_checked_on": "2026-12-22",
            "title": "ताजा आधिकारिक सूचना",
        },
        {
            "candidate_id": "unapproved-domain",
            "daily_publish_approved": True,
            "source_url": "https://news.example.com/story",
            "draft_telegram_hi": "समाचार https://news.example.com/story",
            "editorially_checked_on": "2026-12-22",
        },
    ]
    batch = engine.build_daily_batch(
        registry(),
        {"items": candidates},
        batch_date="2026-12-23",
        min_posts=10,
    )

    assert batch["fresh_approved_notices"] == 1
    assert batch["prepared_posts"] == 10
    assert any(item["content_key"] == "notice:approved" for item in batch["items"])
    assert not any("needs-review" in item["content_key"] for item in batch["items"])


def test_more_than_minimum_approved_notices_are_not_capped():
    notices = []
    for index in range(12):
        url = f"https://dept.gov.in/notice-{index}"
        notices.append({
            "candidate_id": f"approved-{index}",
            "daily_publish_approved": True,
            "source_url": url,
            "draft_telegram_hi": f"सरकारी सूचना {index} {url}",
            "editorially_checked_on": "2026-12-22",
        })
    batch = engine.build_daily_batch(
        {"schemes": []},
        {"items": notices},
        batch_date="2026-12-23",
        min_posts=10,
    )

    assert batch["prepared_posts"] == 12
    assert batch["minimum_met"] is True


def test_same_day_delivery_ids_are_stable_and_published_ids_are_marked_sent():
    first = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)
    delivered = [first["items"][0]["delivery_id"]]
    second = engine.build_daily_batch(
        registry(),
        state={"delivered_ids": delivered, "content_last_used": {}},
        batch_date="2026-12-23",
        min_posts=10,
    )

    assert first["items"][0]["delivery_id"] == second["items"][0]["delivery_id"]
    assert second["items"][0]["status"] == "sent"


def test_publisher_sends_each_ready_item_once_and_persists_history(tmp_path):
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    batch = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)
    batch["items"] = batch["items"][:2]
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    calls = []

    class Response:
        ok = True
        status_code = 200
        text = ""

        def __init__(self, message_id):
            self.message_id = message_id

        def json(self):
            return {"ok": True, "result": {"message_id": self.message_id}}

    class Session:
        def post(self, url, json, timeout):
            calls.append(json)
            return Response(len(calls))

    result = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=Session(),
        sleep_seconds=0,
    )
    assert result["published"] == 2
    assert len(calls) == 2
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert len(state["delivered_ids"]) == 2
    assert len(state["content_last_used"]) == 2

    again = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=Session(),
        sleep_seconds=0,
    )
    assert again["published"] == 0
    assert len(calls) == 2


def test_uncertain_delivery_is_never_retried_automatically(tmp_path):
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    batch = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)
    batch["items"] = batch["items"][:1]
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")

    class BrokenSession:
        def post(self, *args, **kwargs):
            raise requests.Timeout("socket timed out")

    first = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=BrokenSession(),
        sleep_seconds=0,
    )
    assert first["published"] == 0
    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    assert saved["items"][0]["status"] == "delivery_uncertain"

    class MustNotSend:
        def post(self, *args, **kwargs):
            raise AssertionError("uncertain delivery must not be retried")

    second = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=MustNotSend(),
        sleep_seconds=0,
    )
    assert second["published"] == 0


def test_builder_does_not_overwrite_same_day_queue_or_reset_delivery_status(tmp_path):
    registry_path = tmp_path / "registry.json"
    source_path = tmp_path / "source.json"
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    registry_path.write_text(json.dumps(registry(), ensure_ascii=False), encoding="utf-8")
    source_path.write_text(json.dumps({"items": []}), encoding="utf-8")
    batch = engine.build_from_files(
        registry_path=registry_path,
        source_queue_path=source_path,
        queue_path=queue_path,
        state_path=state_path,
        batch_date="2026-12-23",
        min_posts=10,
    )
    batch["items"][0]["status"] = "sent"
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")

    rebuilt = engine.build_from_files(
        registry_path=registry_path,
        source_queue_path=source_path,
        queue_path=queue_path,
        state_path=state_path,
        batch_date="2026-12-23",
        min_posts=10,
    )
    assert rebuilt["items"][0]["status"] == "sent"



def test_approved_notices_are_deduplicated_by_message_and_reject_weak_copy():
    duplicate_text = "यह सरकारी योजना की महत्वपूर्ण सूचना है। https://dept.gov.in/notice"
    candidates = [
        {
            "candidate_id": "same-1",
            "daily_publish_approved": True,
            "source_url": "https://dept.gov.in/notice",
            "draft_telegram_hi": duplicate_text,
            "editorially_checked_on": "2026-12-22",
        },
        {
            "candidate_id": "same-2",
            "daily_publish_approved": True,
            "source_url": "https://dept.gov.in/notice",
            "draft_telegram_hi": duplicate_text,
            "editorially_checked_on": "2026-12-22",
        },
        {
            "candidate_id": "weak",
            "daily_publish_approved": True,
            "source_url": "https://dept.gov.in/weak",
            "draft_telegram_hi": "Update https://dept.gov.in/weak",
            "editorially_checked_on": "2026-12-22",
        },
    ]
    batch = engine.build_daily_batch(
        {"schemes": []}, {"items": candidates}, batch_date="2026-12-23", min_posts=10
    )
    assert batch["fresh_approved_notices"] == 1
    assert batch["prepared_posts"] == 1
    assert [item["content_key"] for item in batch["items"]] == ["notice:same-1"]


def test_daily_publisher_can_limit_each_run_and_reports_published_vs_ready(tmp_path):
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    batch = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    calls = []

    class Response:
        ok = True
        status_code = 200
        text = ""
        def json(self):
            return {"ok": True, "result": {"message_id": len(calls)}}

    class Session:
        def post(self, url, json, timeout):
            calls.append(json)
            return Response()

    result = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=Session(),
        sleep_seconds=0,
        max_posts=2,
    )
    assert result["published"] == 2
    assert result["published_total"] == 2
    assert result["ready_remaining"] == 8
    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    assert saved["prepared_posts"] == 10
    assert saved["published_posts"] == 2
    assert saved["minimum_met"] is True
    assert saved["minimum_published_met"] is False


def test_same_day_rebuild_merges_new_approved_notices_without_resetting_sent_posts(tmp_path):
    registry_path = tmp_path / "registry.json"
    source_path = tmp_path / "source.json"
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    registry_path.write_text(json.dumps(registry(), ensure_ascii=False), encoding="utf-8")
    source_path.write_text(json.dumps({"items": []}), encoding="utf-8")
    first = engine.build_from_files(
        registry_path=registry_path,
        source_queue_path=source_path,
        queue_path=queue_path,
        state_path=state_path,
        batch_date="2026-12-23",
        min_posts=10,
    )
    first["items"][0]["status"] = "sent"
    queue_path.write_text(json.dumps(first, ensure_ascii=False), encoding="utf-8")

    notice_url = "https://dept.gov.in/new-notice"
    source_path.write_text(json.dumps({"items": [{
        "candidate_id": "new-notice",
        "daily_publish_approved": True,
        "source_url": notice_url,
        "draft_telegram_hi": f"यह नई सरकारी सूचना है। {notice_url}",
        "editorially_checked_on": "2026-12-22",
        "title": "नई सूचना",
    }]}, ensure_ascii=False), encoding="utf-8")

    rebuilt = engine.build_from_files(
        registry_path=registry_path,
        source_queue_path=source_path,
        queue_path=queue_path,
        state_path=state_path,
        batch_date="2026-12-23",
        min_posts=10,
    )
    assert rebuilt["items"][0]["status"] == "sent"
    assert any(item["content_key"] == "notice:new-notice" for item in rebuilt["items"])
    assert rebuilt["fresh_approved_notices"] == 1
    assert rebuilt["prepared_posts"] == 11


def test_fresh_only_publisher_sends_approved_notice_not_evergreen_guides(tmp_path):
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    notice_url = "https://dept.gov.in/new-notice"
    service_url = "https://dept.gov.in/apply"
    batch = engine.build_daily_batch(
        registry(),
        {
            "items": [{
                "candidate_id": "approved-fresh-update",
                "daily_publish_approved": True,
                "source_url": notice_url,
                "action_url": service_url,
                "draft_telegram_hi": (
                    f"नई आधिकारिक सूचना: किसानों के लिए आवेदन प्रक्रिया बदली गई है। "
                    f"सूचना: {notice_url} सेवा: {service_url}"
                ),
                "editorially_checked_on": "2026-12-22",
                "title": "किसानों के लिए नई सरकारी सूचना",
            }]
        },
        batch_date="2026-12-23",
        min_posts=10,
    )
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    calls = []

    class Response:
        ok = True
        status_code = 200
        text = ""

        def json(self):
            return {"ok": True, "result": {"message_id": 101}}

    class Session:
        def post(self, url, json, timeout):
            calls.append(json["text"])
            return Response()

    result = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=Session(),
        sleep_seconds=0,
        fresh_only=True,
    )

    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    evergreen = [item for item in saved["items"] if item["content_type"] != "official_notice"]
    fresh = [item for item in saved["items"] if item["content_type"] == "official_notice"]
    assert result["published"] == 1
    assert len(calls) == 1
    assert notice_url in calls[0]
    assert service_url in calls[0]
    assert len(evergreen) == 9
    assert all(item["status"] == "ready" for item in evergreen)
    assert len(fresh) == 1 and fresh[0]["status"] == "sent"


def test_fresh_only_publisher_sends_nothing_when_there_are_no_new_notices(tmp_path):
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    batch = engine.build_daily_batch(registry(), batch_date="2026-12-23", min_posts=10)
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")
    calls = []

    class Session:
        def post(self, *args, **kwargs):
            calls.append(kwargs)
            raise AssertionError("evergreen guides must not be auto-published")

    result = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=Session(),
        sleep_seconds=0,
        fresh_only=True,
    )

    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    assert result["published"] == 0
    assert result["skipped"] == 10
    assert calls == []
    assert all(item["status"] == "ready" for item in saved["items"])



def test_publisher_blocks_exact_content_republished_under_new_daily_delivery_id(tmp_path):
    queue_path = tmp_path / "queue.json"
    state_path = tmp_path / "state.json"
    url = "https://dept.gov.in/notice"
    message = f"नई आधिकारिक सूचना किसानों के लिए उपलब्ध है। मूल सूचना: {url}"
    fingerprint = engine.hashlib.sha256(" ".join(message.casefold().split()).encode("utf-8")).hexdigest()
    state_path.write_text(json.dumps({
        "delivered_ids": [],
        "content_last_used": {},
        "published_content_fingerprints": {fingerprint: "2027-01-01T10:00:00+05:30"},
    }), encoding="utf-8")
    batch = {
        "batch_date": "2027-01-02",
        "minimum_posts": 1,
        "items": [{
            "content_key": "notice:new-candidate-id",
            "content_type": "official_notice",
            "delivery_id": "new-date-specific-delivery-id",
            "source_url": url,
            "telegram_text": message,
            "status": "ready",
        }],
    }
    queue_path.write_text(json.dumps(batch, ensure_ascii=False), encoding="utf-8")

    class MustNotSend:
        def post(self, *args, **kwargs):
            raise AssertionError("identical content must not be sent again")

    result = engine.publish_daily_batch(
        queue_path=queue_path,
        state_path=state_path,
        token="bot-token",
        chat_id="@mp_yojana",
        session=MustNotSend(),
        sleep_seconds=0,
    )
    saved = json.loads(queue_path.read_text(encoding="utf-8"))
    assert result["published"] == 0
    assert saved["items"][0]["status"] == "blocked"
    assert "Duplicate" in saved["items"][0]["error"]
