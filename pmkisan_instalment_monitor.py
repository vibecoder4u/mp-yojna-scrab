"""Detect new PM-KISAN instalment announcements from official government sources.

The monitor intentionally recognises only explicit instalment numbers paired
with release/announcement language. It never predicts the next payment date.
State and Telegram outbox are persisted in JSON so scheduled CI runs can resume.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any, Iterable
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import requests

PMKISAN_URLS = ("https://www.pmkisan.gov.in/", "https://pmkisan.gov.in/")
PIB_RSS_URLS = (
    "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3",
    "https://pib.gov.in/RssMain.aspx?ModId=6&Lang=1&Regid=3",
)
PIB_RSS_URL = PIB_RSS_URLS[0]
PIB_RSS_LANDING_URL = "https://www.pib.gov.in/ViewRss.aspx?lang=1&reg=48"
PIB_RSS_HINDI_URL = "https://www.pib.gov.in/RssMain.aspx?ModId=6&Lang=2&Regid=3"
DEFAULT_STATE = Path("data/pmkisan_monitor_state.json")
ALLOWED_HOSTS = {"pmkisan.gov.in", "www.pmkisan.gov.in", "pib.gov.in", "www.pib.gov.in"}
USER_AGENT = "MPYojana-PMKISAN-Monitor/1.0 (+https://github.com/vibecoder4u/mp-yojna-scrab)"


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data and data.strip():
            self.parts.append(data.strip())


def html_to_text(value: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(value)
        parser.close()
        text = " ".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def is_official_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return parsed.scheme == "https" and (
        host in ALLOWED_HOSTS
        or host.endswith(".pmkisan.gov.in")
        or host.endswith(".pib.gov.in")
    )


def _ascii_digits(value: str) -> str:
    return value.translate(str.maketrans("०१२३४५६७८९", "0123456789"))


def _instalment_matches(text: str) -> list[tuple[int, int, int]]:
    """Return (number, start, end) for explicit English/Hindi instalment labels."""
    text = _ascii_digits(text)
    patterns = (
        re.compile(r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*(?:instal+ments?|installments?)\b", re.I),
        re.compile(r"(?<!\d)(\d{1,2})\s*(?:वीं|वी|वां|वें)\s*किस्त", re.I),
        re.compile(r"किस्त\s*(?:नं(?:बर)?|क्रमांक|संख्या)\.?\s*(\d{1,2})", re.I),
    )
    matches: list[tuple[int, int, int]] = []
    for pattern in patterns:
        for match in pattern.finditer(text):
            raw_number = match.group(1)
            number = int(raw_number)
            if 1 <= number <= 99:
                matches.append((number, match.start(), match.end()))
    return sorted(set(matches), key=lambda item: item[1])


_RELEASE_RE = re.compile(
    r"\b(?:has\s+been\s+|have\s+been\s+|was\s+|were\s+)?"
    r"(?:released|disbursed|transferred|credited|deposited)\b|"
    r"\b(?:release|disbursement|transfer)\s+(?:of|for)\b|"
    r"किस्त\s*(?:जारी|खाते\s+में)|जारी\s+कर\s+दी\s+गई|राशि\s+हस्तांतरित",
    re.I,
)
_UPCOMING_RE = re.compile(
    r"\b(?:will\s+(?:be\s+)?(?:release|released|disburse|disbursed|transfer|transferred)|"
    r"to\s+(?:release|disburse|transfer)|to\s+be\s+released|scheduled\s+to\s+(?:release|disburse|transfer)|"
    r"set\s+to\s+(?:release|disburse|transfer)|is\s+scheduled\s+for\s+release)\b|"
    r"\b(?:release|disbursement)\s+(?:is\s+)?scheduled\b|"
    r"जारी\s+करेंगे|जारी\s+की\s+जाएगी|जारी\s+करने\s+वाले|किस्त\s+मिलेगी",
    re.I,
)

_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7,
    "july": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    "जनवरी": 1, "फरवरी": 2, "मार्च": 3, "अप्रैल": 4, "मई": 5, "जून": 6,
    "जुलाई": 7, "अगस्त": 8, "सितंबर": 9, "सितम्बर": 9, "अक्टूबर": 10,
    "नवंबर": 11, "नवम्बर": 11, "दिसंबर": 12, "दिसम्बर": 12,
}


def extract_explicit_date(text: str) -> str | None:
    text = _ascii_digits(text)
    # 30 October 2026 / 30th Oct 2026
    for match in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?[,]?\s+(20\d{2})\b", text):
        month = _MONTHS.get(match.group(2).lower())
        if month:
            try:
                return datetime(int(match.group(3)), month, int(match.group(1))).date().isoformat()
            except ValueError:
                pass
    # Hindi month names: 15 जनवरी 2027
    for match in re.finditer(r"(?<!\d)(\d{1,2})\s+(जनवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|सितम्बर|अक्टूबर|नवंबर|नवम्बर|दिसंबर|दिसम्बर)\s+(20\d{2})", text):
        month = _MONTHS.get(match.group(2))
        if month:
            try:
                return datetime(int(match.group(3)), month, int(match.group(1))).date().isoformat()
            except ValueError:
                pass
    # October 30, 2026
    for match in re.finditer(r"\b([A-Za-z]{3,9})\s+(\d{1,2}),?\s+(20\d{2})\b", text):
        month = _MONTHS.get(match.group(1).lower())
        if month:
            try:
                return datetime(int(match.group(3)), month, int(match.group(2))).date().isoformat()
            except ValueError:
                pass
    # 30/10/2026 or 30-10-2026
    for match in re.finditer(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b", text):
        try:
            return datetime(int(match.group(3)), int(match.group(2)), int(match.group(1))).date().isoformat()
        except ValueError:
            pass
    return None


def extract_event_date(context: str) -> str | None:
    """Return a date only when it is syntactically tied to the release event.

    This avoids mistaking a PIB page's "Posted On" date for the payment date.
    """
    text = _ascii_digits(context)
    date_token = (
        r"(?:\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]{3,9}\.?[,]?\s+20\d{2}|"
        r"[A-Za-z]{3,9}\s+\d{1,2},?\s+20\d{2}|"
        r"\d{1,2}[/-]\d{1,2}[/-]20\d{2})"
    )
    english_event = (
        r"(?:will\s+(?:be\s+)?(?:released|release|disbursed|disburse|transferred|transfer)|"
        r"to\s+release|to\s+be\s+released|scheduled\s+to\s+release|"
        r"released|disbursed|transferred|release|scheduled)"
    )
    match = re.search(english_event + r"[^.;।]{0,120}?(?:\bon\s+|\bfor\s+)(" + date_token + r")", text, re.I)
    if match:
        return extract_explicit_date(match.group(1))
    hindi_date = r"(?:\d{1,2}\s+(?:जनवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|सितम्बर|अक्टूबर|नवंबर|नवम्बर|दिसंबर|दिसम्बर)\s+20\d{2})"
    match = re.search(hindi_date + r"\s+को[^।]{0,70}(?:जारी|रिलीज|हस्तांतरित)", text)
    if match:
        return extract_explicit_date(match.group(0))
    match = re.search(r"(?:तारीख|दिनांक)\s*[:：-]?\s*(" + hindi_date + r")", text)
    if match:
        return extract_explicit_date(match.group(1))
    return None


def detect_instalment_events(
    title: str,
    body: str,
    source_url: str,
    *,
    published_at: str = "",
) -> list[dict[str, Any]]:
    """Extract only explicit upcoming/released instalment events from official text."""
    if not is_official_url(source_url):
        return []
    full_text = html_to_text(f"{title} {body}")
    if not re.search(r"pm\s*[- ]?\s*kisan|pradhan\s+mantri\s+kisan\s+samman\s+nidhi|पीएम\s*किसान|प्रधानमंत्री\s+किसान\s+सम्मान\s+निधि", full_text, re.I):
        return []

    events: dict[tuple[int, str], dict[str, Any]] = {}
    for number, start, end in _instalment_matches(full_text):
        context = full_text[max(0, start - 180):min(len(full_text), end + 180)]
        # Upcoming takes precedence if text says a release will happen in future.
        if _UPCOMING_RE.search(context):
            event_type = "upcoming"
        elif _RELEASE_RE.search(context):
            event_type = "released"
        else:
            continue
        event_date = extract_event_date(context)
        key = (number, event_type)
        event = {
            "instalment": number,
            "event_type": event_type,
            "event_date": event_date,
            "title": html_to_text(title)[:300],
            "source_url": source_url,
            "published_at": published_at,
            "evidence": context[:500],
        }
        previous = events.get(key)
        if previous is None or (not previous.get("event_date") and event_date):
            events[key] = event
    return list(events.values())


def parse_feed(xml_text: str) -> list[dict[str, str]]:
    """Parse RSS 2.0 or Atom feeds, tolerating common UTF-8 BOM decoding."""
    cleaned = (xml_text or "").lstrip("\\ufeff").strip()
    if cleaned.startswith("ï»¿"):
        cleaned = cleaned[3:].lstrip()
    root = ET.fromstring(cleaned)
    nodes = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "item"]
    if not nodes:
        nodes = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "entry"]
    items: list[dict[str, str]] = []
    for node in nodes:
        values: dict[str, str] = {}
        for child in list(node):
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag == "link":
                values[tag] = child.attrib.get("href") or (child.text or "").strip()
            elif tag in {"title", "description", "summary", "content", "pubdate", "published", "updated"}:
                values[tag] = " ".join(child.itertext()).strip()
        items.append({
            "title": values.get("title", ""),
            "description": values.get("description") or values.get("summary") or values.get("content", ""),
            "link": values.get("link", ""),
            "published_at": values.get("pubdate") or values.get("published") or values.get("updated", ""),
        })
    return items


def load_state(path: Path = DEFAULT_STATE) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"Monitor state file is missing: {path}; initialise it with the committed baseline first")
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot safely read monitor state {path}: {exc}") from exc
    if not isinstance(state, dict) or state.get("schema_version") != 1:
        raise RuntimeError("Unsupported PM-KISAN monitor state schema")
    if not isinstance(state.get("events"), dict) or not isinstance(state.get("outbox"), list):
        raise RuntimeError("PM-KISAN monitor state has an invalid events/outbox structure")
    return state


def save_state(state: dict[str, Any], path: Path = DEFAULT_STATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _event_key(event: dict[str, Any]) -> str:
    return f"{int(event['instalment'])}:{event['event_type']}"


def queue_new_events(state: dict[str, Any], events: Iterable[dict[str, Any]], checked_at: str) -> int:
    added = 0
    latest = int(state.get("latest_confirmed_instalment", 0))
    for event in sorted(events, key=lambda item: (int(item["instalment"]), item["event_type"])):
        number = int(event["instalment"])
        if number <= latest:
            continue
        key = _event_key(event)
        if key in state["events"]:
            continue
        record = dict(event)
        record.update({"detected_at": checked_at, "notification_status": "pending"})
        state["events"][key] = record
        state["outbox"].append({"event_key": key, "status": "pending", "created_at": checked_at})
        added += 1
        if event["event_type"] == "released":
            state["latest_confirmed_instalment"] = max(latest, number)
            latest = number
    state["last_checked_at"] = checked_at
    return added


def _ordinal_hi(number: int) -> str:
    special = {1: "पहली", 2: "दूसरी", 3: "तीसरी"}
    return special.get(number, f"{number}वीं")


def format_hindi_alert(event: dict[str, Any]) -> str:
    number = int(event["instalment"])
    ordinal = _ordinal_hi(number)
    date_text = event.get("event_date")
    title = event.get("title") or "सरकारी सूचना"
    display_date = ""
    if date_text:
        try:
            parsed_date = datetime.strptime(date_text, "%Y-%m-%d")
            display_date = parsed_date.strftime("%d-%m-%Y")
        except ValueError:
            display_date = str(date_text)
    if event["event_type"] == "upcoming":
        headline = f"📢 PM-KISAN: {ordinal} किस्त को लेकर सरकारी घोषणा"
        detail = (
            f"सरकारी सूचना में PM-KISAN की {number}वीं किस्त जारी करने की बात कही गई है।\n"
            + (f"घोषित तारीख: {display_date}\n" if date_text else "किस्त जारी होने की तारीख इस सूचना में स्पष्ट नहीं मिली।\n")
            + "यह घोषणा है; इसे भुगतान पूरा होने की पुष्टि न समझें।"
        )
    else:
        headline = f"✅ PM-KISAN: {ordinal} किस्त जारी"
        detail = (
            f"सरकारी स्रोत के अनुसार PM-KISAN की {number}वीं किस्त जारी/हस्तांतरित की गई है।\n"
            + (f"जारी होने की तारीख: {display_date}\n" if date_text else "")
            + "पात्र किसान अपनी व्यक्तिगत भुगतान स्थिति आधिकारिक पोर्टल पर देखें।"
        )
    return (
        f"{headline}\n\n{detail}\n\n"
        f"सरकारी सूचना: {event['source_url']}\n"
        f"स्रोत शीर्षक: {title}\n\n"
        "किसी अनधिकृत व्यक्ति को OTP, बैंक विवरण या पैसे न दें।"
    )


def send_telegram(text: str, token: str, chat_id: str, *, session: Any = requests) -> dict[str, Any]:
    if not token or not chat_id:
        raise ValueError("Telegram bot token and channel/chat ID are required")
    response = session.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data={"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        timeout=25,
    )
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise RuntimeError(f"Telegram rejected the message: {payload}")
    return payload.get("result", {})



def publish_pending(
    state: dict[str, Any],
    state_path: Path,
    token: str,
    chat_id: str,
    *,
    session: Any = requests,
    max_workers: int = 3,
) -> dict[str, Any]:
    """Send queued PM-KISAN alerts independently.

    A slow or rejected Telegram request only consumes one worker. Reservation
    and result updates are saved per message so a stopped run does not mark
    alerts that were never started as uncertain.
    """
    if not token or not chat_id:
        pending = sum(1 for row in state["outbox"] if row.get("status") == "pending")
        return {"sent": 0, "uncertain": 0, "failures": [], "pending": pending}

    state_lock = threading.Lock()
    sent = 0
    uncertain = 0
    failures: list[str] = []
    telegram_errors: list[str] = []

    with state_lock:
        for entry in state["outbox"]:
            if entry.get("status") == "reserved":
                entry["status"] = "uncertain"
                event = state["events"].get(entry.get("event_key"), {})
                event["notification_status"] = "uncertain"
                event["notification_note"] = (
                    "A previous run stopped during this send; check the channel before any manual retry."
                )
                uncertain += 1
        save_state(state, state_path)

    pending_keys = [
        str(entry.get("event_key"))
        for entry in state["outbox"]
        if entry.get("status") == "pending"
    ]

    def send_one(event_key: str) -> tuple[str, str]:
        with state_lock:
            entry = next(
                (row for row in state["outbox"] if row.get("event_key") == event_key),
                None,
            )
            event = state["events"].get(event_key)
            if entry is None or entry.get("status") != "pending":
                return "skipped", ""
            if not event:
                entry["status"] = "blocked"
                save_state(state, state_path)
                return "blocked", f"Orphaned outbox event: {event_key}"

            reserved_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            entry.update({"status": "reserved", "reserved_at": reserved_at})
            event["notification_status"] = "reserved"
            save_state(state, state_path)
            message = format_hindi_alert(dict(event))

        try:
            result = send_telegram(message, token, chat_id, session=session)
            delivery_status = "sent"
            error = ""
            message_id = result.get("message_id")
        except Exception as exc:
            delivery_status = "uncertain"
            error = str(exc)[:500]
            message_id = None

        with state_lock:
            entry = next(
                (row for row in state["outbox"] if row.get("event_key") == event_key),
                None,
            )
            event = state["events"].get(event_key, {})
            if entry is not None:
                entry["status"] = delivery_status
                if delivery_status == "sent":
                    entry.update({
                        "sent_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                        "telegram_message_id": message_id,
                    })
                else:
                    entry["error"] = error
            event["notification_status"] = delivery_status
            if delivery_status == "uncertain":
                event["notification_note"] = (
                    "Delivery result is uncertain; check the channel before any manual retry."
                )
            save_state(state, state_path)
        return delivery_status, (f"{event_key}: {error}" if error else "")

    if pending_keys:
        workers = max(1, min(int(max_workers), 3, len(pending_keys)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pmkisan-alert") as pool:
            futures = [pool.submit(send_one, event_key) for event_key in pending_keys]
            for future in as_completed(futures):
                status, failure = future.result()
                if status == "sent":
                    sent += 1
                elif status == "uncertain":
                    uncertain += 1
                    failures.append(failure)
                    telegram_errors.append(failure)
                elif failure:
                    failures.append(failure)

    return {
        "sent": sent,
        "uncertain": uncertain,
        "failures": failures,
        "telegram_errors": telegram_errors,
        "pending": sum(1 for row in state["outbox"] if row.get("status") == "pending"),
    }

def _fetch(session: Any, url: str) -> str:
    if not is_official_url(url):
        raise ValueError(f"Refusing to fetch non-official URL: {url}")
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/rss+xml,*/*;q=0.8",
        "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
        "Referer": PIB_RSS_LANDING_URL,
    }
    try:
        response = session.get(url, headers=headers, timeout=25)
    except requests.exceptions.SSLError as first_error:
        # Some Ubuntu runners have a newer OS CA bundle than certifi. Retry
        # with the system trust store, never with certificate verification off.
        system_ca = Path("/etc/ssl/certs/ca-certificates.crt")
        if not system_ca.exists():
            raise first_error
        response = session.get(url, headers=headers, timeout=25, verify=str(system_ca))
    response.raise_for_status()
    final_url = getattr(response, "url", url) or url
    if not is_official_url(final_url):
        raise ValueError(f"Official source redirected to an untrusted host: {final_url}")

    # Requests can guess ISO-8859-1 for XML feeds that are actually UTF-8,
    # turning the UTF-8 BOM into the visible sequence "ï»¿". Prefer the
    # XML bytes and UTF-8-SIG decoding when available.
    raw_content = getattr(response, "content", None)
    if isinstance(raw_content, (bytes, bytearray)):
        try:
            text = bytes(raw_content).decode("utf-8-sig")
        except UnicodeDecodeError:
            text = response.text
    else:
        text = response.text
    return (text or "").lstrip("\\ufeff").replace("ï»¿", "", 1).strip()


def _first_success(session: Any, urls: Iterable[str], label: str) -> tuple[str, str, list[str]]:
    errors: list[str] = []
    for url in urls:
        try:
            return url, _fetch(session, url), errors
        except Exception as exc:
            errors.append(f"{label} at {url}: {exc}")
    raise RuntimeError(" | ".join(errors))


def scan_official_sources(*, session: Any = requests) -> tuple[list[dict[str, Any]], list[str]]:
    """Read the official PM-KISAN portal and PIB press-release RSS feed."""
    if session is requests:
        session = requests.Session()
    events: list[dict[str, Any]] = []
    successes: list[str] = []
    errors: list[str] = []

    try:
        url, homepage, failed_hosts = _first_success(session, PMKISAN_URLS, "PM-KISAN portal")
        successes.append(url)
        errors.extend(failed_hosts)
        events.extend(detect_instalment_events("PM-KISAN official portal", homepage, url))
    except Exception as exc:
        errors.append(f"PM-KISAN portal: {exc}")

    try:
        # Load the official PIB RSS directory first so ASP.NET session cookies
        # are retained for the feed request.
        try:
            _fetch(session, PIB_RSS_LANDING_URL)
        except Exception as exc:
            errors.append(f"PIB RSS directory: {exc}")

        feed_items: list[dict[str, str]] = []
        feed_url = ""
        feed_urls = (*PIB_RSS_URLS, PIB_RSS_HINDI_URL)
        feed_errors: list[str] = []
        for candidate_url in feed_urls:
            try:
                candidate_text = _fetch(session, candidate_url)
                try:
                    parsed_items = parse_feed(candidate_text)
                except ET.ParseError as exc:
                    preview = re.sub(r"\s+", " ", candidate_text[:180]).strip()
                    raise ValueError(f"response was not RSS/XML; preview={preview!r}") from exc
                if not parsed_items:
                    raise ValueError("PIB feed contained no parsable entries")
                feed_url, feed_items = candidate_url, parsed_items
                break
            except Exception as exc:
                feed_errors.append(f"{candidate_url}: {exc}")
        if not feed_url:
            raise RuntimeError("No official PIB RSS feed could be read: " + " | ".join(feed_errors))
        successes.append(feed_url)
        for item in feed_items[:30]:
            url = item.get("link", "")
            combined = f"{item.get('title', '')} {item.get('description', '')}"
            if not re.search(r"pm\s*[- ]?\s*kisan|pradhan\s+mantri\s+kisan|पीएम\s*किसान", combined, re.I):
                continue
            if not is_official_url(url) or urlparse(url).hostname not in {"pib.gov.in", "www.pib.gov.in"}:
                continue
            try:
                article = _fetch(session, url)
                events.extend(detect_instalment_events(
                    item.get("title", ""), f"{item.get('description', '')} {article}", url,
                    published_at=item.get("published_at", ""),
                ))
            except Exception as exc:
                errors.append(f"PIB article {url}: {exc}")
                # RSS title/description are still published by PIB; keep them as
                # official discovery evidence but include a warning for the
                # failed full-article fetch, so a human can inspect the link.
                events.extend(detect_instalment_events(
                    item.get("title", ""), item.get("description", ""), url,
                    published_at=item.get("published_at", ""),
                ))
    except Exception as exc:
        errors.append(f"PIB RSS: {exc}")

    if not successes:
        raise RuntimeError("All official PM-KISAN/PIB sources failed: " + " | ".join(errors))
    deduped: dict[tuple[int, str], dict[str, Any]] = {}
    for event in events:
        key = (int(event["instalment"]), event["event_type"])
        prior = deduped.get(key)
        if prior is None or (not prior.get("event_date") and event.get("event_date")):
            deduped[key] = event
    statuses = successes + [f"WARNING: {error}" for error in errors]
    return list(deduped.values()), statuses


def run(*, state_path: Path = DEFAULT_STATE, session: Any = requests, send: bool = True) -> int:
    state = load_state(state_path)
    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    detected, source_status = scan_official_sources(session=session)
    added = queue_new_events(state, detected, checked_at)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    sent = 0
    failures: list[str] = []
    telegram_errors: list[str] = []
    if send and token and chat_id:
        delivery = publish_pending(
            state,
            state_path,
            token,
            chat_id,
            session=session,
        )
        sent = delivery["sent"]
        failures.extend(delivery["failures"])
        telegram_errors.extend(delivery["telegram_errors"])
    elif send and any(row.get("status") == "pending" for row in state["outbox"]):
        failures.append("Telegram secrets are not configured; alerts remain in the persistent pending outbox.")

    state["last_sources"] = source_status
    save_state(state, state_path)
    print(
        "PM-KISAN scan complete | "
        f"sources_ok={len([s for s in source_status if not s.startswith('WARNING:')])} | "
        f"candidates={len(detected)} | new_alerts={added} | telegram_sent={sent}"
    )
    for status in source_status:
        print(status)
    for failure in failures:
        print(f"NOTICE: {failure}")
    print(f"State saved: {state_path}")
    # A partial scan is still useful when at least one official source
    # succeeded. Keep source warnings visible in the log, but fail the run only
    # when Telegram delivery itself had an uncertain result. If all sources
    # fail, scan_official_sources raises and main() returns 2.
    return 1 if telegram_errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor official PM-KISAN instalment announcements")
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE, help="Persistent JSON state path")
    parser.add_argument("--no-send", action="store_true", help="Queue new events without sending Telegram messages")
    args = parser.parse_args()
    try:
        return run(state_path=args.state, send=not args.no_send)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
