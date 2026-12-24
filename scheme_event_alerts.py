"""Detect and publish explicit application-window dates from official MP/central scheme notices.

Only direct, official, changed/new notice content is considered by the crawler.
The event parser requires a date in the same sentence as an application action;
it deliberately ignores generic dates and dates that have already passed.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests

DEFAULT_STATE = Path("data/scheme_event_alert_state.json")
ALLOWED_SUFFIXES = (".gov.in", ".nic.in", ".mpdage.org")
MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7,
    "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    "जनवरी": 1, "फरवरी": 2, "मार्च": 3, "अप्रैल": 4, "मई": 5, "जून": 6,
    "जुलाई": 7, "अगस्त": 8, "सितंबर": 9, "सितम्बर": 9, "अक्टूबर": 10,
    "नवंबर": 11, "नवम्बर": 11, "दिसंबर": 12, "दिसम्बर": 12,
}
DATE_TOKEN = (
    r"(?:\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\.?[,]?\s+20\d{2}|"
    r"[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2}|"
    r"\d{1,2}\s+(?:जनवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|सितम्बर|अक्टूबर|नवंबर|नवम्बर|दिसंबर|दिसम्बर)\s+20\d{2}|"
    r"\d{1,2}[/-]\d{1,2}[/-]20\d{2})"
)
DATE_RE = re.compile(DATE_TOKEN, re.I)
EXTENSION_RE = re.compile(
    r"(?:deadline|last\s+date|closing\s+date).{0,45}(?:extend(?:ed|s|ing)?|extension)|"
    r"(?:extend(?:ed|s|ing)?|extension).{0,45}(?:deadline|last\s+date|closing\s+date)|"
    r"(?:अंतिम\s*(?:तिथि|तारीख)|आवेदन\s*(?:की\s*)?अंतिम\s*(?:तिथि|तारीख)).{0,45}(?:बढ़ा|विस्तार|बढ़ाई)|"
    r"(?:बढ़ा|विस्तार|बढ़ाई).{0,45}(?:अंतिम\s*(?:तिथि|तारीख)|आवेदन)",
    re.I,
)
DEADLINE_RE = re.compile(
    r"\b(?:last\s+date|deadline|closing\s+date|last\s+day|apply\s+by|submit\s+by|"
    r"applications?\s+(?:close|closes|closed)|registration\s+(?:closes|closed))\b|"
    r"अंतिम\s*(?:तिथि|तारीख|दिन)|आवेदन.{0,35}(?:अंतिम\s*(?:तिथि|तारीख)|तक)|"
    r"पंजीयन.{0,35}(?:अंतिम\s*(?:तिथि|तारीख)|तक)|अंतिम\s*(?:तिथि|तारीख).{0,35}आवेदन",
    re.I,
)
OPEN_RE = re.compile(
    r"\bapplications?\b.{0,80}\b(?:are|is|will\s+be|were)?\s*(?:now\s+)?open\b|"
    r"\bapplication\s+(?:window|process)\s+(?:is\s+)?(?:open|start(?:s|ed)?|begin(?:s|ning)?)\b|"
    r"\bapplications?\s+(?:will\s+)?(?:start|started|begin|begins|open)\b|"
    r"\bregistration\s+(?:is\s+)?open\b|"
    r"\bregistration\s+(?:starts|started|begins)\b|"
    r"\bapply\s+from\b|\binviting\s+applications?\b|"
    r"आवेदन.{0,35}(?:शुरू|प्रारंभ|खुला|खुले|आमंत्रित|स्वीकार)|"
    r"पंजीयन.{0,35}(?:शुरू|प्रारंभ|खुला|खुले)|"
    r"(?:शुरू|प्रारंभ|खुला|खुले).{0,35}(?:आवेदन|पंजीयन)",
    re.I,
)
APPLICATION_RE = re.compile(
    r"application|registration|enrol|enroll|apply|आवेदन|पंजीयन|पंजीकरण|नामांकन",
    re.I,
)


def _ascii_digits(value: str) -> str:
    return value.translate(str.maketrans("०१२३४५६७८९", "0123456789"))


def _parse_date(token: str) -> date | None:
    value = _ascii_digits(token.strip().replace(",", ""))
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            cleaned = re.sub(r"(?<=\d)(?:st|nd|rd|th)\b", "", value, flags=re.I)
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    match = re.fullmatch(
        r"(\d{1,2})\s+(जनवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|सितम्बर|अक्टूबर|नवंबर|नवम्बर|दिसंबर|दिसम्बर)\s+(20\d{2})",
        value,
        re.I,
    )
    if match:
        month = MONTHS.get(match.group(2).lower())
        try:
            return date(int(match.group(3)), month or 1, int(match.group(1)))
        except ValueError:
            return None
    return None


def _sentences(text: str) -> list[str]:
    return [
        re.sub(r"\s+", " ", value).strip()
        for value in re.split(r"(?<=[.!?।])\s+|\n+", text or "")
        if len(value.strip()) >= 12
    ]


def is_official_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url).strip())
        host = (parsed.hostname or "").lower().rstrip(".")
        return (
            parsed.scheme == "https"
            and not parsed.username
            and not parsed.password
            and any(host == suffix.lstrip(".") or host.endswith(suffix) for suffix in ALLOWED_SUFFIXES)
        )
    except ValueError:
        return False


def detect_scheme_date_events(
    scheme_id: str,
    scheme_name_hi: str,
    title: str,
    body: str,
    source_url: str,
    *,
    retrieval_method: str = "direct",
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return explicit future/current application dates, never generic page dates."""
    if not scheme_id or scheme_id == "discovery" or not is_official_url(source_url):
        return []
    if retrieval_method != "direct":
        return []
    current_day = today or datetime.now(ZoneInfo("Asia/Kolkata")).date()
    title_text = re.sub(r"\s+", " ", title or "").strip()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for sentence in _sentences(body):
        normalized = _ascii_digits(sentence)
        for match in DATE_RE.finditer(normalized):
            parsed = _parse_date(match.group(0))
            if parsed is None or parsed < current_day:
                continue
            left = normalized[max(0, match.start() - 110):match.start()]
            right = normalized[match.end():min(len(normalized), match.end() + 90)]
            context = f"{left} {right} {normalized}"
            if not APPLICATION_RE.search(context):
                continue
            if EXTENSION_RE.search(context) and (DEADLINE_RE.search(context) or "अंतिम" in context.lower()):
                event_type = "application_deadline_extended"
            elif DEADLINE_RE.search(context):
                event_type = "application_deadline"
            elif OPEN_RE.search(context):
                event_type = "application_open"
            else:
                continue
            event_date = parsed.isoformat()
            key = (event_type, event_date)
            event = {
                "scheme_id": scheme_id,
                "scheme_name_hi": scheme_name_hi,
                "event_type": event_type,
                "event_date": event_date,
                "title": title_text[:240],
                "source_url": source_url,
                "evidence": normalized[:360],
                "retrieval_method": retrieval_method,
            }
            found.setdefault(key, event)
    return list(found.values())


def format_hindi_alert(event: dict[str, Any]) -> str:
    date_value = date.fromisoformat(str(event["event_date"]))
    display_date = date_value.strftime("%d-%m-%Y")
    scheme = str(event.get("scheme_name_hi") or "सरकारी योजना")
    event_type = str(event["event_type"])
    if event_type == "application_open":
        headline = f"🟢 {scheme}: आवेदन शुरू होने की सूचना"
        detail = f"आधिकारिक सूचना में आवेदन शुरू होने की तारीख {display_date} दी गई है।"
    elif event_type == "application_deadline_extended":
        headline = f"🔔 {scheme}: आवेदन की अंतिम तारीख बढ़ाई गई"
        detail = f"आधिकारिक सूचना के अनुसार नई अंतिम तारीख {display_date} है।"
    else:
        headline = f"📅 {scheme}: आवेदन की अंतिम तारीख"
        detail = f"आधिकारिक सूचना में आवेदन की अंतिम तारीख {display_date} दी गई है।"
    lines = [
        headline, "", detail,
        "आवेदन करने से पहले पात्रता और शर्तें मूल सरकारी नोटिस में जाँचें।",
        f"📄 सरकारी नोटिस: {event['source_url']}",
    ]
    return "\n".join(lines)


def load_event_state(path: Path = DEFAULT_STATE) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": 1, "events": {}, "outbox": []}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot safely read scheme event state {path}: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise RuntimeError("Unsupported scheme event alert state schema")
    if not isinstance(state.get("events"), dict) or not isinstance(state.get("outbox"), list):
        raise RuntimeError("Scheme event alert state has invalid events/outbox fields")
    return state


def save_event_state(state: dict[str, Any], path: Path = DEFAULT_STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def queue_detected_events(
    state: dict[str, Any], events: list[dict[str, Any]], detected_at: str
) -> int:
    added = 0
    for event in events:
        raw_key = "|".join((
            str(event.get("scheme_id") or ""),
            str(event.get("event_type") or ""),
            str(event.get("event_date") or ""),
        ))
        event_id = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:24]
        if event_id in state["events"]:
            continue
        record = dict(event)
        record.update({"event_id": event_id, "detected_at": detected_at, "delivery_status": "pending"})
        state["events"][event_id] = record
        state["outbox"].append({"event_id": event_id, "status": "pending", "created_at": detected_at})
        added += 1
    state["last_scan_at"] = detected_at
    return added


def publish_pending(
    state_path: Path = DEFAULT_STATE,
    *,
    token: str = "",
    chat_id: str = "",
    session: Any = requests,
    max_workers: int = 3,
) -> dict[str, int]:
    """Deliver every alert as its own message, with isolated bounded workers.

    A slow Telegram request occupies only one worker. Other queued alerts can
    still be delivered. Each item is reserved immediately before its own send
    and its final result is saved independently.
    """
    state = load_event_state(state_path)
    if not token or not chat_id:
        pending = sum(1 for row in state["outbox"] if row.get("status") == "pending")
        print(f"Scheme date alerts waiting for Telegram credentials: {pending}")
        return {"sent": 0, "pending": pending, "uncertain": 0}

    state_lock = threading.Lock()
    sent = 0
    uncertain = 0

    # A reservation left by a stopped previous run has an unknown delivery
    # result. Do not resend it automatically, since that could create a
    # duplicate message.
    with state_lock:
        for row in state["outbox"]:
            if row.get("status") == "reserved":
                row["status"] = "uncertain"
                event = state["events"].get(row.get("event_id"), {})
                event["delivery_status"] = "uncertain"
                event["delivery_note"] = (
                    "Previous run stopped during this send; check the channel before any manual retry."
                )
                uncertain += 1
        save_event_state(state, state_path)

    pending_ids = [
        str(row.get("event_id"))
        for row in state["outbox"]
        if row.get("status") == "pending"
    ]

    def send_one(event_id: str) -> str:
        with state_lock:
            row = next(
                (item for item in state["outbox"] if item.get("event_id") == event_id),
                None,
            )
            event = state["events"].get(event_id)
            if row is None or row.get("status") != "pending":
                return "skipped"
            if not event:
                row["status"] = "blocked"
                save_event_state(state, state_path)
                return "blocked"

            # Reserve only when a worker is ready to send. If the process is
            # interrupted, alerts not yet picked up remain safely pending.
            row["status"] = "reserved"
            row["reserved_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            event["delivery_status"] = "reserved"
            save_event_state(state, state_path)
            message = format_hindi_alert(dict(event))

        try:
            response = session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data={
                    "chat_id": chat_id,
                    "text": message,
                    "disable_web_page_preview": True,
                },
                timeout=(8, 25),
            )
            response.raise_for_status()
            payload = response.json()
            if not payload.get("ok"):
                raise RuntimeError("Telegram returned ok=false")
            result = payload.get("result") or {}
            delivery_status = "sent"
            error = ""
            message_id = result.get("message_id")
        except Exception as exc:
            delivery_status = "uncertain"
            error = str(exc)[:500]
            message_id = None

        with state_lock:
            row = next(
                (item for item in state["outbox"] if item.get("event_id") == event_id),
                None,
            )
            event = state["events"].get(event_id, {})
            if row is not None:
                row["status"] = delivery_status
                if delivery_status == "sent":
                    row["sent_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
                    row["telegram_message_id"] = message_id
                else:
                    row["error"] = error
            event["delivery_status"] = delivery_status
            if delivery_status == "uncertain":
                event["delivery_note"] = (
                    "Delivery result is uncertain; check the channel before any manual retry."
                )
            save_event_state(state, state_path)
        return delivery_status

    if pending_ids:
        workers = max(1, min(int(max_workers), 3, len(pending_ids)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="telegram-alert") as pool:
            futures = [pool.submit(send_one, event_id) for event_id in pending_ids]
            for future in as_completed(futures):
                status = future.result()
                if status == "sent":
                    sent += 1
                elif status == "uncertain":
                    uncertain += 1

    pending = sum(1 for row in state["outbox"] if row.get("status") == "pending")
    print(
        f"Scheme date alert delivery | sent={sent} | pending={pending} | "
        f"uncertain={uncertain} | workers={min(max(1, int(max_workers)), 3)}"
    )
    return {"sent": sent, "pending": pending, "uncertain": uncertain}

def main() -> int:
    parser = argparse.ArgumentParser(description="Publish verified official scheme date alerts")
    parser.add_argument("command", choices=("publish",))
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    args = parser.parse_args()
    result = publish_pending(
        args.state,
        token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
        chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
    )
    return 1 if result["uncertain"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
