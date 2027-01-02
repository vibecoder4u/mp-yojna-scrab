"""Daily Hindi content planner for MP Yojana.

Creates a minimum-sized daily editorial batch from the curated official scheme
registry. It rotates explanatory angles and never invents application dates,
benefits, eligibility or new announcements. Fresh source candidates count only
after an explicit editorial approval flag is added by a reviewer.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

ROOT = Path(__file__).resolve().parent
REGISTRY_PATH = ROOT / "data" / "official_sources.json"
SOURCE_QUEUE_PATH = ROOT / "data" / "source_review_queue.json"
QUEUE_PATH = ROOT / "data" / "daily_content_queue.json"
STATE_PATH = ROOT / "data" / "daily_content_state.json"
LOCAL_TZ = ZoneInfo("Asia/Kolkata")
DEFAULT_MIN_POSTS = 10
PLANNER_VERSION = 3
MAX_SOURCE_AGE_DAYS = 30
TELEGRAM_MAX_CHARS = 3900


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read {path}: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def _official_https(url: str) -> bool:
    try:
        parsed = urlparse(str(url).strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        return parsed.scheme == "https" and any(
            host.endswith(suffix) for suffix in (".gov.in", ".nic.in", ".mpdage.org")
        )
    except ValueError:
        return False


def _current_day(value: str | date | None = None) -> date:
    if isinstance(value, date):
        return value
    if value:
        return date.fromisoformat(value)
    return datetime.now(LOCAL_TZ).date()


def _source_url(scheme: dict[str, Any]) -> str:
    for url in scheme.get("sources", []):
        if _official_https(url):
            return str(url).strip()
    candidate = str(scheme.get("scheme_info_url") or "").strip()
    return candidate if _official_https(candidate) else ""


def _action_url(scheme: dict[str, Any]) -> str:
    for key in ("application_or_service_url", "application_url", "beneficiary_status_url"):
        candidate = str(scheme.get(key) or "").strip()
        if _official_https(candidate):
            return candidate
    return ""


def _make_scheme_variants(scheme: dict[str, Any], day: date) -> list[dict[str, Any]]:
    scheme_id = str(scheme.get("id") or "").strip()
    name = str(scheme.get("name_hi") or "").strip()
    source = _source_url(scheme)
    action = _action_url(scheme)
    checked = str(scheme.get("source_checked_on") or "").strip()
    if not (scheme_id and name and source and action and checked):
        return []
    try:
        checked_date = date.fromisoformat(checked)
    except ValueError:
        return []
    if checked_date > day or (day - checked_date).days > MAX_SOURCE_AGE_DAYS:
        return []

    department = str(scheme.get("department_hi") or "").strip()
    notes = str(scheme.get("notes_hi") or "").strip()
    route = str(scheme.get("application_mode") or "").strip()
    window = str(scheme.get("current_window_note_hi") or "").strip()
    action_label = str(scheme.get("action_label_hi") or "सरकारी सेवा / पोर्टल").strip()
    source_line = f"📄 आधिकारिक योजना जानकारी: {source}"
    action_line = f"🔗 {action_label}: {action}"
    footer = (
        f"{action_line}\n{source_line}\n"
        f"स्रोत जाँच की तारीख: {checked}\n"
        "ℹ️ यह जानकारी योजना समझाने के लिए है। इसे नई आवेदन अवधि खुलने की घोषणा न मानें।"
    )

    variants: list[dict[str, Any]] = []
    if notes:
        text = (
            f"📢 {name}\n\n"
            f"योजना के बारे में\n{notes}\n"
            + (f"\nसंबंधित विभाग: {department}\n" if department else "\n")
            + footer
        )
        variants.append({
            "content_key": f"scheme:{scheme_id}:overview",
            "content_type": "scheme_explainer",
            "title": f"{name} — योजना की जानकारी",
            "telegram_text": text,
        })
    if route:
        text = (
            f"📝 {name} — जानकारी / सेवा कैसे लें?\n\n"
            f"सरकारी प्रक्रिया\n{route}\n\n"
            + (f"संबंधित विभाग: {department}\n\n" if department else "")
            + footer
        )
        variants.append({
            "content_key": f"scheme:{scheme_id}:access",
            "content_type": "application_route",
            "title": f"{name} — सरकारी प्रक्रिया",
            "telegram_text": text,
        })
    if window:
        text = (
            f"📅 {name} — आवेदन की तारीख को लेकर जरूरी जानकारी\n\n"
            f"{window}\n\n"
            "आवेदन शुरू होने या अंतिम तारीख के बारे में तभी भरोसा करें जब संबंधित "
            "सरकारी विभाग की नई, तारीख वाली सूचना उपलब्ध हो। केवल पोर्टल खुलने से "
            "आवेदन चालू होने की पुष्टि नहीं होती।\n\n"
            + footer
        )
        variants.append({
            "content_key": f"scheme:{scheme_id}:window",
            "content_type": "application_window_guide",
            "title": f"{name} — आवेदन अवधि की जानकारी",
            "telegram_text": text,
        })

    result = []
    for item in variants:
        message = item["telegram_text"].strip()
        if len(message) > TELEGRAM_MAX_CHARS or source not in message or action not in message:
            continue
        result.append({
            **item,
            "scheme_id": scheme_id,
            "scheme_name_hi": name,
            "source_url": source,
            "action_url": action,
            "source_checked_on": checked,
            "telegram_text": message,
        })
    return result


def _approved_notice_items(source_queue: dict[str, Any], day: date) -> list[dict[str, Any]]:
    approved: list[dict[str, Any]] = []
    seen_candidates: set[str] = set()
    seen_messages: set[str] = set()
    for candidate in source_queue.get("items", []):
        if not isinstance(candidate, dict) or candidate.get("daily_publish_approved") is not True:
            continue
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        source = str(candidate.get("source_url") or "").strip()
        message = str(candidate.get("draft_telegram_hi") or "").strip()
        if not candidate_id or candidate_id in seen_candidates or not _official_https(source) or source not in message:
            continue
        if len(message) < 40 or len(message) > TELEGRAM_MAX_CHARS:
            continue
        # Require meaningful Hindi copy; a URL-only or English-only item must
        # never help the daily minimum appear complete.
        devanagari_letters = sum(1 for char in message if "\u0900" <= char <= "\u097f" and char.isalpha())
        if devanagari_letters < 5:
            continue
        checked = str(candidate.get("editorially_checked_on") or "")
        try:
            checked_date = date.fromisoformat(checked)
        except ValueError:
            continue
        if checked_date.isoformat() != checked or checked_date > day or (day - checked_date).days > MAX_SOURCE_AGE_DAYS:
            continue
        action = str(candidate.get("action_url") or candidate.get("beneficiary_status_url") or "").strip()
        if action and (not _official_https(action) or action not in message):
            continue
        normalized_message = " ".join(message.lower().split())
        message_fingerprint = hashlib.sha256(normalized_message.encode("utf-8")).hexdigest()
        if message_fingerprint in seen_messages:
            continue
        seen_candidates.add(candidate_id)
        seen_messages.add(message_fingerprint)
        approved.append({
            "content_key": f"notice:{candidate_id}",
            "content_type": "official_notice",
            "scheme_id": str(candidate.get("scheme_id") or ""),
            "scheme_name_hi": str(candidate.get("scheme_name_hi") or ""),
            "title": str(candidate.get("title") or "सरकारी योजना अपडेट"),
            "telegram_text": message,
            "source_url": source,
            "action_url": action,
            "source_checked_on": checked,
            "editorially_approved": True,
        })
    return approved


def build_daily_batch(
    registry: dict[str, Any],
    source_queue: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
    *,
    batch_date: str | date | None = None,
    min_posts: int = DEFAULT_MIN_POSTS,
) -> dict[str, Any]:
    """Build at least min_posts when the curated registry has enough valid topics."""
    if min_posts < 1:
        raise ValueError("min_posts must be at least 1")
    day = _current_day(batch_date)
    state = state or {}
    history = state.get("content_last_used", {})
    if not isinstance(history, dict):
        history = {}
    delivered_today = state.get("delivered_ids", [])
    if not isinstance(delivered_today, list):
        delivered_today = []
    batch_prefix = day.isoformat() + ":"

    approved_notices = _approved_notice_items(source_queue or {}, day)
    items: list[dict[str, Any]] = []
    for notice in approved_notices:
        delivery_id = hashlib.sha256(f"{batch_prefix}{notice['content_key']}".encode()).hexdigest()[:24]
        items.append({**notice, "delivery_id": delivery_id, "status": "ready"})

    # One post per scheme per day first, to keep the base batch diverse.
    schemes = [
        s for s in registry.get("schemes", [])
        if isinstance(s, dict)
    ]
    schemes.sort(key=lambda s: str(s.get("id") or ""))
    pool: list[dict[str, Any]] = []
    for scheme in schemes:
        pool.extend(_make_scheme_variants(scheme, day))

    chosen_scheme_ids: set[str] = set()
    target_evergreen = max(0, min_posts - len(items))
    ordinal = day.toordinal()
    start = ordinal % max(1, len(schemes))
    rotated = schemes[start:] + schemes[:start]
    scheme_ranks = {str(s.get("id") or ""): index for index, s in enumerate(schemes)}
    if target_evergreen > 0:
        for scheme in rotated:
            scheme_id = str(scheme.get("id") or "")
            if not scheme_id or scheme_id in chosen_scheme_ids:
                continue
            variants = [p for p in pool if p["scheme_id"] == scheme_id]
            if not variants:
                continue
            # Prefer the angle least recently used. The date-based tie-break rotates
            # formats deterministically, so rerunning a workflow produces the same batch.
            def last_used(item: dict[str, Any]) -> str:
                return str(history.get(item["content_key"]) or "")
            desired_angle = (ordinal + scheme_ranks.get(scheme_id, 0)) % 3
            variants.sort(key=lambda item: (
                last_used(item),
                (["overview", "access", "window"].index(item["content_key"].rsplit(":", 1)[-1]) - desired_angle) % 3,
            ))
            chosen = variants[0]
            delivery_id = hashlib.sha256(f"{batch_prefix}{chosen['content_key']}".encode()).hexdigest()[:24]
            status = "sent" if delivery_id in delivered_today else "ready"
            items.append({**chosen, "delivery_id": delivery_id, "status": status})
            chosen_scheme_ids.add(scheme_id)
            if len([p for p in items if p.get("content_type") != "official_notice"]) >= target_evergreen:
                break

    # If the registry has fewer unique schemes than the target, fill only with
    # distinct, verified angles. Never duplicate a message merely to hit 10.
    if len(items) < min_posts:
        used_keys = {item["content_key"] for item in items}
        for candidate in pool:
            if candidate["content_key"] in used_keys:
                continue
            delivery_id = hashlib.sha256(f"{batch_prefix}{candidate['content_key']}".encode()).hexdigest()[:24]
            items.append({
                **candidate,
                "delivery_id": delivery_id,
                "status": "sent" if delivery_id in delivered_today else "ready",
            })
            used_keys.add(candidate["content_key"])
            if len(items) >= min_posts:
                break

    # Approved fresh notices above the minimum are useful too; never discard them.
    existing_ids = {item["delivery_id"] for item in items}
    for notice in approved_notices:
        delivery_id = hashlib.sha256(f"{batch_prefix}{notice['content_key']}".encode()).hexdigest()[:24]
        if delivery_id not in existing_ids:
            items.append({**notice, "delivery_id": delivery_id, "status": "ready"})

    count_ready_or_sent = len(items)
    return {
        "schema_version": 1,
        "planner_version": PLANNER_VERSION,
        "batch_date": day.isoformat(),
        "timezone": "Asia/Kolkata",
        "minimum_posts": min_posts,
        "prepared_posts": count_ready_or_sent,
        "minimum_met": count_ready_or_sent >= min_posts,
        "shortfall": max(0, min_posts - count_ready_or_sent),
        "fresh_approved_notices": len(approved_notices),
        "evergreen_posts": sum(1 for item in items if item.get("content_type") != "official_notice"),
        "content_pool_size": len(pool),
        "unique_scheme_topics": len({item["scheme_id"] for item in pool}),
        "rotation_days_at_minimum": len(pool) // min_posts,
        "published_posts": sum(1 for item in items if item.get("status") == "sent"),
        "ready_posts": sum(1 for item in items if item.get("status") == "ready"),
        "failed_posts": 0,
        "blocked_posts": 0,
        "minimum_published_met": False,
        "items": items,
        "generated_at": datetime.now(LOCAL_TZ).isoformat(),
    }


def build_from_files(
    *,
    registry_path: Path = REGISTRY_PATH,
    source_queue_path: Path = SOURCE_QUEUE_PATH,
    queue_path: Path = QUEUE_PATH,
    state_path: Path = STATE_PATH,
    batch_date: str | date | None = None,
    min_posts: int = DEFAULT_MIN_POSTS,
) -> dict[str, Any]:
    registry = _read_json(registry_path, {"schemes": []})
    source_queue = _read_json(source_queue_path, {"items": []})
    state = _read_json(state_path, {"content_last_used": {}, "delivered_ids": []})
    if not state_path.exists():
        _write_json(state_path, state)
    day = _current_day(batch_date)
    existing_batch = _read_json(queue_path, {})
    # A same-day rerun preserves already-selected posts and delivery statuses,
    # but merges in newly editor-approved notices discovered later that day.
    if (
        isinstance(existing_batch, dict)
        and existing_batch.get("batch_date") == day.isoformat()
        and existing_batch.get("planner_version") == PLANNER_VERSION
    ):
        existing_items = existing_batch.get("items", [])
        existing_keys = {
            str(item.get("content_key") or "")
            for item in existing_items if isinstance(item, dict)
        }
        refreshed = build_daily_batch(
            registry, source_queue, state, batch_date=day, min_posts=min_posts
        )
        additions = [
            item for item in refreshed.get("items", [])
            if item.get("content_type") == "official_notice"
            and item.get("content_key") not in existing_keys
        ]
        if additions:
            existing_batch["items"].extend(additions)
            existing_batch["fresh_approved_notices"] = len({
                item.get("content_key") for item in existing_batch["items"]
                if item.get("content_type") == "official_notice"
            })
            existing_batch["prepared_posts"] = sum(
                1 for item in existing_batch["items"] if item.get("status") != "blocked"
            )
            existing_batch["minimum_met"] = existing_batch["prepared_posts"] >= int(existing_batch.get("minimum_posts") or min_posts)
            existing_batch["shortfall"] = max(
                0, int(existing_batch.get("minimum_posts") or min_posts) - existing_batch["prepared_posts"]
            )
            existing_batch["ready_posts"] = sum(1 for item in existing_batch["items"] if item.get("status") == "ready")
            existing_batch["published_posts"] = sum(1 for item in existing_batch["items"] if item.get("status") == "sent")
            existing_batch["failed_posts"] = sum(1 for item in existing_batch["items"] if item.get("status") == "failed")
            _write_json(queue_path, existing_batch)
        return existing_batch
    batch = build_daily_batch(
        registry, source_queue, state, batch_date=day, min_posts=min_posts
    )
    _write_json(queue_path, batch)
    return batch


def publish_daily_batch(
    *,
    queue_path: Path = QUEUE_PATH,
    state_path: Path = STATE_PATH,
    token: str | None = None,
    chat_id: str | None = None,
    session: Any = requests,
    sleep_seconds: float = 1.0,
    max_posts: int | None = None,
    fresh_only: bool = False,
) -> dict[str, Any]:
    token = token or os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = chat_id or os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return {"published": 0, "skipped": 0, "reason": "Telegram credentials are not configured."}
    if max_posts is not None and max_posts < 1:
        raise ValueError("max_posts must be at least 1")
    batch = _read_json(queue_path, {})
    state = _read_json(state_path, {"content_last_used": {}, "delivered_ids": []})
    if not isinstance(batch, dict) or not isinstance(batch.get("items"), list):
        raise RuntimeError("Daily content queue has an invalid structure")
    delivered = set(state.get("delivered_ids", []))
    history = state.setdefault("content_last_used", {})
    # Cross-day content dedupe: delivery IDs include the date, so they alone
    # cannot stop the same notice being republished on the next day's batch.
    published_fingerprints = state.setdefault("published_content_fingerprints", {})
    if not isinstance(published_fingerprints, dict):
        published_fingerprints = {}
        state["published_content_fingerprints"] = published_fingerprints
    sent = 0
    skipped = 0
    for item in batch["items"]:
        if max_posts is not None and sent >= max_posts:
            break
        # Scheduled automatic publishing must never treat static evergreen
        # explainers as breaking updates. Keep them in the editorial queue,
        # but send only explicitly approved, fresh official notices.
        if fresh_only and item.get("content_type") != "official_notice":
            skipped += 1
            continue
        delivery_id = str(item.get("delivery_id") or "")
        if not delivery_id or delivery_id in delivered or item.get("status") in {"sent", "pending", "delivery_uncertain"}:
            skipped += 1
            continue
        message = str(item.get("telegram_text") or "")
        source = str(item.get("source_url") or "")
        # Normalise whitespace only: meaningful edits remain eligible, exact
        # copies from a different candidate ID or a later date do not.
        message_fingerprint = hashlib.sha256(" ".join(message.casefold().split()).encode("utf-8")).hexdigest()
        if message_fingerprint in published_fingerprints:
            item["status"] = "blocked"
            item["error"] = "Duplicate of content already published on " + str(published_fingerprints[message_fingerprint])
            skipped += 1
            _write_json(queue_path, batch)
            continue
        action = str(item.get("action_url") or "")
        if not message or len(message) > TELEGRAM_MAX_CHARS or not _official_https(source) or source not in message:
            item["status"] = "blocked"
            item["error"] = "Missing official source link or message length/content validation failed."
            skipped += 1
            continue
        if action and (not _official_https(action) or action not in message):
            item["status"] = "blocked"
            item["error"] = "The official action link is missing or invalid."
            skipped += 1
            continue
        # Persist the reservation before the network call. A timeout is treated
        # as uncertain and is never retried automatically to prevent duplicates.
        item["status"] = "pending"
        _write_json(queue_path, batch)
        try:
            response = session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": message, "disable_web_page_preview": False},
                timeout=20,
            )
        except requests.RequestException as exc:
            item["status"] = "delivery_uncertain"
            item["error"] = str(exc)[:300]
            _write_json(queue_path, batch)
            skipped += 1
            break
        if not response.ok:
            item["status"] = "failed"
            item["error"] = f"Telegram API error {response.status_code}: {str(response.text)[:200]}"
            _write_json(queue_path, batch)
            skipped += 1
            continue
        result = response.json().get("result", {})
        item["status"] = "sent"
        item["message_id"] = str(result.get("message_id", ""))
        item["published_at"] = datetime.now(LOCAL_TZ).isoformat()
        delivered.add(delivery_id)
        state["delivered_ids"] = sorted(delivered)
        history[str(item.get("content_key") or delivery_id)] = item["published_at"]
        published_fingerprints[message_fingerprint] = item["published_at"]
        # Bound state growth while retaining a long enough duplicate window.
        if len(published_fingerprints) > 5000:
            oldest = sorted(published_fingerprints.items(), key=lambda pair: str(pair[1]))
            for old_key, _ in oldest[:len(published_fingerprints) - 4000]:
                published_fingerprints.pop(old_key, None)
        _write_json(state_path, state)
        _write_json(queue_path, batch)
        sent += 1
        if sleep_seconds:
            time.sleep(sleep_seconds)
    statuses = [str(item.get("status") or "") for item in batch["items"]]
    batch["prepared_posts"] = sum(1 for status in statuses if status != "blocked")
    batch["published_posts"] = statuses.count("sent")
    batch["ready_posts"] = statuses.count("ready")
    batch["failed_posts"] = statuses.count("failed")
    batch["blocked_posts"] = statuses.count("blocked")
    minimum = int(batch.get("minimum_posts") or DEFAULT_MIN_POSTS)
    batch["minimum_met"] = batch["prepared_posts"] >= minimum
    batch["minimum_published_met"] = batch["published_posts"] >= minimum
    batch["shortfall"] = max(0, minimum - batch["prepared_posts"])
    batch["delivery_shortfall"] = max(0, minimum - batch["published_posts"])
    batch["last_publish_checked_at"] = datetime.now(LOCAL_TZ).isoformat()
    _write_json(queue_path, batch)
    return {
        "published": sent,
        "skipped": skipped,
        "batch_date": batch.get("batch_date"),
        "published_total": batch["published_posts"],
        "ready_remaining": batch["ready_posts"],
        "minimum_published_met": batch["minimum_published_met"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and publish the daily MP Yojana Hindi content batch.")
    parser.add_argument("command", choices=("build", "publish", "build-and-publish"))
    parser.add_argument("--date", dest="batch_date", help="Batch date in Asia/Kolkata, YYYY-MM-DD.")
    parser.add_argument("--min-posts", type=int, default=int(os.getenv("DAILY_MIN_POSTS", DEFAULT_MIN_POSTS)))
    parser.add_argument("--max-posts", type=int, help="Maximum posts to send in this run; omit to send all ready items.")
    parser.add_argument(
        "--fresh-only",
        action="store_true",
        help="Publish only explicitly approved fresh official notices; leave evergreen guides in the queue.",
    )
    args = parser.parse_args()
    if args.command in {"build", "build-and-publish"}:
        batch = build_from_files(batch_date=args.batch_date, min_posts=args.min_posts)
        print(json.dumps({
            "batch_date": batch["batch_date"],
            "minimum_posts": batch["minimum_posts"],
            "prepared_posts": batch["prepared_posts"],
            "minimum_met": batch["minimum_met"],
            "fresh_approved_notices": batch["fresh_approved_notices"],
            "content_pool_size": batch.get("content_pool_size", 0),
            "rotation_days_at_minimum": batch.get("rotation_days_at_minimum", 0),
            "shortfall": batch.get("shortfall", 0),
        }, ensure_ascii=False))
        if not batch["minimum_met"]:
            print(f"Daily target short by {batch['shortfall']} verified posts.", file=sys.stderr)
    if args.command in {"publish", "build-and-publish"}:
        result = publish_daily_batch(max_posts=args.max_posts, fresh_only=args.fresh_only)
        print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
