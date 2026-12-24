from __future__ import annotations

import os
import json
import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from html import escape

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, HttpUrl

from hindi_writer import render_hindi_posts
from change_tracker import revision_hash

load_dotenv()
DB_PATH = Path(os.getenv("DATABASE_PATH", "data/mp_yojana.db"))
SOURCE_QUEUE_PATH = Path(os.getenv("SOURCE_REVIEW_QUEUE_PATH", "data/source_review_queue.json"))
SOURCE_STATE_PATH = Path(os.getenv("SOURCE_MONITOR_STATE_PATH", "data/source_monitor_state.json"))
DAILY_QUEUE_PATH = Path(os.getenv("DAILY_CONTENT_QUEUE_PATH", "data/daily_content_queue.json"))
app = FastAPI(title="MP Yojana", version="0.1.0", description="Verified scheme publishing desk")

SCHEMA = """
CREATE TABLE IF NOT EXISTS schemes (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 name TEXT NOT NULL,
 department TEXT DEFAULT '',
 purpose TEXT DEFAULT '',
 eligibility TEXT DEFAULT '',
 benefit TEXT DEFAULT '',
 documents TEXT DEFAULT '',
 opening_date TEXT DEFAULT '',
 closing_date TEXT DEFAULT '',
 application_url TEXT DEFAULT '',
 application_link_label TEXT DEFAULT '',
 application_process TEXT DEFAULT '',
 source_reference_text TEXT DEFAULT '',
 official_source_url TEXT NOT NULL,
 source_checked_on TEXT DEFAULT '',
 status TEXT NOT NULL DEFAULT 'draft',
 approved INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS publications (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 scheme_id INTEGER NOT NULL,
 platform TEXT NOT NULL,
 message_id TEXT DEFAULT '',
 published_at TEXT NOT NULL,
 revision_hash TEXT DEFAULT '',
 publication_status TEXT NOT NULL DEFAULT 'sent',
 FOREIGN KEY(scheme_id) REFERENCES schemes(id)
);
CREATE TABLE IF NOT EXISTS source_publications (
 candidate_id TEXT PRIMARY KEY,
 content_hash TEXT NOT NULL,
 source_url TEXT NOT NULL,
 message_id TEXT DEFAULT '',
 published_at TEXT NOT NULL,
 publication_status TEXT NOT NULL DEFAULT 'pending'
);
"""

@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        # SQLite does not add columns when a table already exists.
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(schemes)")}
        for column in ("application_link_label", "application_process", "source_reference_text"):
            if column not in existing:
                conn.execute(f"ALTER TABLE schemes ADD COLUMN {column} TEXT DEFAULT ''")
        publication_columns = {row["name"] for row in conn.execute("PRAGMA table_info(publications)")}
        for column, definition in (
            ("revision_hash", "TEXT DEFAULT ''"),
            ("publication_status", "TEXT NOT NULL DEFAULT 'sent'"),
        ):
            if column not in publication_columns:
                conn.execute(f"ALTER TABLE publications ADD COLUMN {column} {definition}")
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_publications_unique_revision
            ON publications(scheme_id, platform, revision_hash)
            WHERE revision_hash <> ''
        """)
        yield conn
        conn.commit()
    finally:
        conn.close()

class SourceCandidatePublishIn(BaseModel):
    telegram_text: str = Field(min_length=30, max_length=3900)
    confirmed_official_source: bool = False


class DailyNoticeApprovalIn(BaseModel):
    telegram_text: str = Field(min_length=40, max_length=3900)
    editorially_checked_on: str = Field(min_length=10, max_length=10)
    confirmed_official_source: bool = False


class SchemeIn(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    department: str = ""
    purpose: str = ""
    eligibility: str = ""
    benefit: str = ""
    documents: str = ""
    opening_date: str = ""
    closing_date: str = ""
    application_url: str = ""
    application_link_label: str = ""
    application_process: str = ""
    source_reference_text: str = ""
    official_source_url: str = Field(min_length=8)
    source_checked_on: str = ""
    status: str = "draft"

def clean_date(value: str, field: str) -> str:
    if not value:
        return ""
    try:
        date.fromisoformat(value)
    except ValueError:
        raise HTTPException(422, f"{field} must use YYYY-MM-DD")
    return value

def scheme_dict(row):
    return dict(row)

def render_posts(s: dict) -> tuple[str, str]:
    """Render original Hindi copy from structured, editor-reviewed facts."""
    try:
        return render_hindi_posts(s)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

@app.get("/health")
def health():
    return {"ok": True, "service": "mp-yojana", "version": app.version}

@app.post("/api/schemes")
def create_scheme(payload: SchemeIn):
    data = payload.model_dump()
    data["opening_date"] = clean_date(data["opening_date"], "opening_date")
    data["closing_date"] = clean_date(data["closing_date"], "closing_date")
    if data["opening_date"] and data["closing_date"] and data["closing_date"] < data["opening_date"]:
        raise HTTPException(422, "closing_date cannot be earlier than opening_date")
    if data["status"] not in {"draft", "needs_review", "verified", "open", "closed", "upcoming"}:
        raise HTTPException(422, "Invalid status")
    now = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO schemes(name,department,purpose,eligibility,benefit,documents,opening_date,closing_date,application_url,application_link_label,application_process,source_reference_text,official_source_url,source_checked_on,status,created_at,updated_at)
            VALUES(:name,:department,:purpose,:eligibility,:benefit,:documents,:opening_date,:closing_date,:application_url,:application_link_label,:application_process,:source_reference_text,:official_source_url,:source_checked_on,:status,:now,:now)""",
            {**data, "now": now},
        )
        return {"id": cur.lastrowid, "saved": True}

@app.get("/api/schemes")
def list_schemes():
    with db() as conn:
        rows = conn.execute("SELECT * FROM schemes ORDER BY updated_at DESC").fetchall()
        return [scheme_dict(r) for r in rows]

@app.get("/api/source-candidates")
def list_source_candidates():
    if not SOURCE_QUEUE_PATH.exists():
        return []
    try:
        queue = json.loads(SOURCE_QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Cannot read source review queue: {exc}") from exc
    items = queue.get("items", []) if isinstance(queue, dict) else []
    if not isinstance(items, list):
        raise HTTPException(500, "Source review queue has an invalid structure")
    with db() as conn:
        published = {
            row["candidate_id"]: row["publication_status"]
            for row in conn.execute("SELECT candidate_id, publication_status FROM source_publications")
        }
    result = []
    for item in items:
        if not isinstance(item, dict):
            continue
        row = dict(item)
        row["local_publication_status"] = published.get(row.get("candidate_id"), "not_published")
        result.append(row)
    return result


@app.post("/api/source-candidates/{candidate_id}/daily-approval")
def approve_source_candidate_for_daily(candidate_id: str, payload: DailyNoticeApprovalIn):
    """Mark a reviewed official notice as eligible for the daily 10+ content batch."""
    if not payload.confirmed_official_source:
        raise HTTPException(409, "पहले मूल सरकारी सूचना और पोस्ट के सभी तथ्यों की जाँच करें।")

    try:
        checked_date = date.fromisoformat(payload.editorially_checked_on)
    except ValueError as exc:
        raise HTTPException(422, "editorially_checked_on must use YYYY-MM-DD") from exc
    if checked_date.isoformat() != payload.editorially_checked_on:
        raise HTTPException(422, "editorially_checked_on must use YYYY-MM-DD")
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    if checked_date > today:
        raise HTTPException(422, "संपादकीय जाँच की तारीख भविष्य में नहीं हो सकती।")
    if (today - checked_date).days > 30:
        raise HTTPException(422, "दैनिक बैच में शामिल करने से पहले मूल सूचना की दोबारा जाँच करें।")

    if not SOURCE_QUEUE_PATH.exists():
        raise HTTPException(404, "Source review queue does not exist. Run source_extractor.py scan first.")
    try:
        queue = json.loads(SOURCE_QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Cannot read source review queue: {exc}") from exc
    items = queue.get("items", []) if isinstance(queue, dict) else []
    if not isinstance(items, list):
        raise HTTPException(500, "Source review queue has an invalid structure")
    candidate = next((item for item in items if isinstance(item, dict) and item.get("candidate_id") == candidate_id), None)
    if not candidate:
        raise HTTPException(404, "Source candidate not found")

    source_url = str(candidate.get("source_url") or "").strip()
    source_host = source_url.split("/", 3)[2].lower() if source_url.startswith("https://") else ""
    if not source_url.startswith("https://") or not any(
        source_host.endswith(suffix) for suffix in (".gov.in", ".nic.in", ".mpdage.org")
    ):
        raise HTTPException(409, "Candidate source is not an approved HTTPS government domain")
    message = payload.telegram_text.strip()
    if source_url not in message:
        raise HTTPException(422, "Hindi post must retain the original official source link")
    action_url = str(candidate.get("beneficiary_status_url") or candidate.get("action_url") or "").strip()
    if action_url:
        action_host = action_url.split("/", 3)[2].lower() if action_url.startswith("https://") else ""
        if not action_url.startswith("https://") or not any(
            action_host.endswith(suffix) for suffix in (".gov.in", ".nic.in", ".mpdage.org")
        ):
            raise HTTPException(409, "Candidate action link is not an approved HTTPS government URL")
        if action_url not in message:
            raise HTTPException(422, "Hindi post must retain the official service/status link")
    devanagari_letters = sum(1 for char in message if "\u0900" <= char <= "\u097f" and char.isalpha())
    if devanagari_letters < 5:
        raise HTTPException(422, "दैनिक पोस्ट में उपयोगी हिंदी विवरण जोड़ें; केवल लिंक पर्याप्त नहीं है।")

    candidate["draft_telegram_hi"] = message
    candidate["daily_publish_approved"] = True
    candidate["editorially_checked_on"] = checked_date.isoformat()
    candidate["daily_approval_updated_at"] = datetime.now(timezone.utc).isoformat()
    queue["items"] = items
    queue["updated_at"] = datetime.now(timezone.utc).isoformat()
    temp_path = SOURCE_QUEUE_PATH.with_suffix(SOURCE_QUEUE_PATH.suffix + ".tmp")
    try:
        temp_path.write_text(json.dumps(queue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp_path.replace(SOURCE_QUEUE_PATH)
    except OSError as exc:
        raise HTTPException(500, f"Cannot persist daily approval: {exc}") from exc
    return {
        "approved_for_daily_batch": True,
        "candidate_id": candidate_id,
        "editorially_checked_on": checked_date.isoformat(),
        "message": "अगले दैनिक बैच में शामिल करने योग्य चिन्हित किया गया।",
    }


@app.get("/api/source-health")
def source_health():
    """Expose scan freshness, coverage and source failures to the local dashboard."""
    if not SOURCE_STATE_PATH.exists():
        return {
            "available": False,
            "status": "not_run",
            "last_scan_at": None,
            "summary": {},
            "fetch_failures": [],
        }
    try:
        state = json.loads(SOURCE_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Cannot read source monitor state: {exc}") from exc
    if not isinstance(state, dict):
        raise HTTPException(500, "Source monitor state has an invalid structure")
    summary = state.get("last_scan_summary") or {}
    if not isinstance(summary, dict):
        summary = {}
    else:
        summary = dict(summary)
    # Queue edits are persisted independently of the last source scan. Report
    # the live queue count so a manually dismissed false positive is not shown
    # as still awaiting review.
    if SOURCE_QUEUE_PATH.exists():
        try:
            current_queue = json.loads(SOURCE_QUEUE_PATH.read_text(encoding="utf-8"))
            current_items = current_queue.get("items", []) if isinstance(current_queue, dict) else []
            if isinstance(current_items, list):
                summary["review_candidates"] = len(current_items)
        except (OSError, json.JSONDecodeError):
            pass
    failures = []
    for item in state.get("last_source_log", []):
        if not isinstance(item, dict) or item.get("status") != "fetch_failed":
            continue
        url = str(item.get("url") or "")
        host = url.split("/", 3)[2].lower() if url.startswith("https://") else ""
        if not any(host.endswith(suffix) for suffix in (".gov.in", ".nic.in", ".mpdage.org")):
            continue
        failures.append({
            "scheme_id": str(item.get("scheme_id") or ""),
            "url": url,
            "error": str(item.get("error") or "Source fetch failed")[:400],
        })
    failed_count = int(summary.get("sources_failed") or len(failures))
    ok_count = int(summary.get("sources_ok") or 0)
    status = "healthy" if ok_count and not failed_count else ("partial" if ok_count else "unavailable")
    last_scan_at = state.get("last_scan_at")
    if last_scan_at:
        try:
            scan_time = datetime.fromisoformat(str(last_scan_at).replace("Z", "+00:00"))
            if scan_time.tzinfo is None:
                scan_time = scan_time.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - scan_time).total_seconds() > 36 * 60 * 60:
                status = "stale"
        except ValueError:
            status = "stale"
    return {
        "available": True,
        "status": status,
        "last_scan_at": last_scan_at,
        "summary": summary,
        "fetch_failures": failures[:20],
    }


@app.get("/api/daily-content")
def daily_content():
    """Return the prepared daily 10+ Hindi content batch for dashboard review."""
    if not DAILY_QUEUE_PATH.exists():
        return {
            "available": False,
            "batch_date": None,
            "minimum_posts": 10,
            "prepared_posts": 0,
            "minimum_met": False,
            "fresh_approved_notices": 0,
            "items": [],
        }
    try:
        batch = json.loads(DAILY_QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Cannot read daily content queue: {exc}") from exc
    if not isinstance(batch, dict) or not isinstance(batch.get("items", []), list):
        raise HTTPException(500, "Daily content queue has an invalid structure")
    items = batch.get("items", [])
    statuses = [str(item.get("status") or "") for item in items if isinstance(item, dict)]
    minimum = int(batch.get("minimum_posts") or 10)
    prepared = sum(1 for status in statuses if status != "blocked")
    published = statuses.count("sent")
    ready = statuses.count("ready")
    failed = statuses.count("failed")
    return {
        "available": True,
        "batch_date": batch.get("batch_date"),
        "timezone": batch.get("timezone", "Asia/Kolkata"),
        "minimum_posts": minimum,
        "prepared_posts": prepared,
        "minimum_met": prepared >= minimum,
        "published_posts": published,
        "ready_posts": ready,
        "failed_posts": failed,
        "minimum_published_met": published >= minimum,
        "delivery_shortfall": max(0, minimum - published),
        "fresh_approved_notices": int(batch.get("fresh_approved_notices") or 0),
        "evergreen_posts": int(batch.get("evergreen_posts") or 0),
        "content_pool_size": int(batch.get("content_pool_size") or 0),
        "rotation_days_at_minimum": int(batch.get("rotation_days_at_minimum") or 0),
        "items": items,
    }


@app.post("/api/source-candidates/{candidate_id}/publish")
def publish_source_candidate(candidate_id: str, payload: SourceCandidatePublishIn):
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise HTTPException(503, "Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    if not payload.confirmed_official_source:
        raise HTTPException(409, "पहले मूल सरकारी सूचना खोलकर तथ्य जाँचें और पुष्टि करें।")

    if not SOURCE_QUEUE_PATH.exists():
        raise HTTPException(404, "Source review queue does not exist. Run source_extractor.py scan first.")
    try:
        queue = json.loads(SOURCE_QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(500, f"Cannot read source review queue: {exc}") from exc
    items = queue.get("items", []) if isinstance(queue, dict) else []
    candidate = next((item for item in items if item.get("candidate_id") == candidate_id), None)
    if not candidate:
        raise HTTPException(404, "Source candidate not found")
    source_url = str(candidate.get("source_url") or "").strip()
    if not source_url.startswith("https://") or not any(
        (source_url.split("/", 3)[2].lower()).endswith(suffix)
        for suffix in (".gov.in", ".nic.in", ".mpdage.org")
    ):
        raise HTTPException(409, "Candidate source is not an approved HTTPS government domain")
    if source_url not in payload.telegram_text:
        raise HTTPException(422, "Telegram text must retain the original official source link")
    action_url = str(candidate.get("beneficiary_status_url") or candidate.get("action_url") or "").strip()
    if action_url:
        if not action_url.startswith("https://") or not any(
            (action_url.split("/", 3)[2].lower()).endswith(suffix)
            for suffix in (".gov.in", ".nic.in", ".mpdage.org")
        ):
            raise HTTPException(409, "Candidate action link is not an approved HTTPS government URL")
        if action_url not in payload.telegram_text:
            raise HTTPException(422, "Telegram text must retain the official service/status link")

    content_hash = hashlib.sha256(payload.telegram_text.encode("utf-8")).hexdigest()
    reserved_at = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        existing = conn.execute(
            "SELECT publication_status FROM source_publications WHERE candidate_id=?",
            (candidate_id,),
        ).fetchone()
        if existing:
            if existing["publication_status"] == "pending":
                raise HTTPException(409, "A publish attempt is pending or delivery is uncertain. Check the channel before retrying.")
            if existing["publication_status"] == "sent":
                raise HTTPException(409, "This source update has already been published.")
        try:
            conn.execute(
                """INSERT INTO source_publications(candidate_id,content_hash,source_url,message_id,published_at,publication_status)
                   VALUES(?,?,?,'',?,'pending')
                   ON CONFLICT(candidate_id) DO UPDATE SET content_hash=excluded.content_hash,
                     source_url=excluded.source_url,message_id='',published_at=excluded.published_at,
                     publication_status='pending'""",
                (candidate_id, content_hash, source_url, reserved_at),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "This source update is already reserved for publishing.") from exc

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": payload.telegram_text, "disable_web_page_preview": False},
            timeout=20,
        )
    except requests.RequestException as exc:
        # Telegram may have accepted the message before the connection failed.
        # Keep the reservation so the same notice cannot be sent twice blindly.
        raise HTTPException(502, "Telegram delivery is uncertain. Check the channel before retrying.") from exc

    if not response.ok:
        with db() as conn:
            conn.execute(
                "DELETE FROM source_publications WHERE candidate_id=? AND publication_status='pending'",
                (candidate_id,),
            )
        raise HTTPException(502, f"Telegram API error: {response.text[:300]}")

    result = response.json().get("result", {})
    message_id = str(result.get("message_id", ""))
    with db() as conn:
        conn.execute(
            """UPDATE source_publications SET message_id=?, published_at=?, publication_status='sent'
               WHERE candidate_id=? AND publication_status='pending'""",
            (message_id, datetime.now(timezone.utc).isoformat(), candidate_id),
        )
    return {"published": True, "candidate_id": candidate_id, "message_id": message_id}


@app.get("/api/schemes/{scheme_id}")
def get_scheme(scheme_id: int):
    with db() as conn:
        row = conn.execute("SELECT * FROM schemes WHERE id=?", (scheme_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Scheme not found")
        return scheme_dict(row)

@app.post("/api/schemes/{scheme_id}/approve")
def approve_scheme(scheme_id: int):
    with db() as conn:
        row = conn.execute("SELECT * FROM schemes WHERE id=?", (scheme_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Scheme not found")
        if not row["official_source_url"] or not row["source_checked_on"]:
            raise HTTPException(409, "Add the official source and source_checked_on date before approval")
        # Approval requires Hindi editorial copy and two valid HTTPS links.
        render_posts(dict(row))
        conn.execute("UPDATE schemes SET approved=1,status='verified',updated_at=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), scheme_id))
        return {"approved": True, "id": scheme_id}

@app.get("/api/schemes/{scheme_id}/posts")
def get_posts(scheme_id: int):
    with db() as conn:
        row = conn.execute("SELECT * FROM schemes WHERE id=?", (scheme_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Scheme not found")
        tg, wa = render_posts(dict(row))
        return {"telegram": tg, "whatsapp": wa}

@app.post("/api/schemes/{scheme_id}/publish")
def publish(scheme_id: int):
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        raise HTTPException(503, "Telegram is not configured. Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID.")
    with db() as conn:
        row = conn.execute("SELECT * FROM schemes WHERE id=?", (scheme_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Scheme not found")
        s = dict(row)
        if not s["approved"]:
            raise HTTPException(409, "Only approved schemes can be published")
        tg, _ = render_posts(s)
        current_revision = revision_hash(s)
        existing = conn.execute(
            """SELECT publication_status, message_id FROM publications
               WHERE scheme_id=? AND platform='telegram' AND revision_hash=?""",
            (scheme_id, current_revision),
        ).fetchone()
        if existing:
            if existing["publication_status"] == "pending":
                raise HTTPException(409, "A publish attempt is pending or its delivery is uncertain. Check the channel before retrying.")
            if existing["publication_status"] == "sent":
                raise HTTPException(409, "This exact scheme version has already been published.")
            raise HTTPException(409, "This scheme version has a previous publish record; review it before retrying.")

        reserved_at = datetime.now(timezone.utc).isoformat()
        try:
            conn.execute(
                """INSERT INTO publications(scheme_id,platform,message_id,published_at,revision_hash,publication_status)
                   VALUES(?,?,?,?,?,'pending')""",
                (scheme_id, "telegram", "", reserved_at, current_revision),
            )
            # Persist the reservation before calling Telegram. If the network
            # drops after Telegram accepts the message, a retry must not duplicate it.
            conn.commit()
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This scheme version is already reserved for publishing.")

    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": tg, "disable_web_page_preview": False},
            timeout=20,
        )
    except requests.RequestException as exc:
        # Keep the reservation: Telegram may have accepted the message before
        # the connection failed. A human should check the channel first.
        raise HTTPException(502, "Telegram delivery is uncertain. Check the channel before attempting another send.") from exc

    if not response.ok:
        with db() as conn:
            conn.execute(
                """DELETE FROM publications
                   WHERE scheme_id=? AND platform='telegram' AND revision_hash=? AND publication_status='pending'""",
                (scheme_id, current_revision),
            )
        raise HTTPException(502, f"Telegram API error: {response.text[:300]}")

    result = response.json().get("result", {})
    msg_id = str(result.get("message_id", ""))
    with db() as conn:
        conn.execute(
            """UPDATE publications SET message_id=?, publication_status='sent', published_at=?
               WHERE scheme_id=? AND platform='telegram' AND revision_hash=? AND publication_status='pending'""",
            (msg_id, datetime.now(timezone.utc).isoformat(), scheme_id, current_revision),
        )
    return {"published": True, "message_id": msg_id, "revision": current_revision}

@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse("""<!doctype html><html lang="hi"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MP Yojana Desk</title><style>
body{font:16px system-ui;background:#f4f6f8;color:#17202a;margin:0}header{background:#123d32;color:white;padding:22px 5vw}
main{max-width:1100px;margin:24px auto;padding:0 16px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}
.card{background:white;border:1px solid #dce3e8;border-radius:12px;padding:18px}label{display:block;font-weight:600;margin:10px 0 4px}
input,textarea,select{width:100%;box-sizing:border-box;padding:10px;border:1px solid #bdc8d0;border-radius:7px;font:inherit}
textarea{min-height:65px}button{background:#176b52;color:white;border:0;border-radius:7px;padding:10px 14px;cursor:pointer;margin:6px 5px 6px 0}
button.secondary{background:#46545e}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f8f9;padding:12px;border-radius:8px}
.item{border-top:1px solid #e1e6e9;padding:12px 0}.muted{color:#5b6870;font-size:14px}.status{font-size:12px;background:#edf2ef;padding:3px 8px;border-radius:20px}
@media(max-width:760px){.grid{grid-template-columns:1fr}}
</style><header><h1>MP Yojana — Scheme Publishing Desk</h1><div>मध्य प्रदेश की योजनाओं की जानकारी • स्रोत पहले, प्रकाशन बाद में</div></header>
<main>
<section class="card"><h2>रोज़ के 10+ उपयोगी पोस्ट</h2><p class="muted">योजना जानकारी, सरकारी आवेदन मार्ग और आवेदन अवधि की सरल हिंदी व्याख्या। नई सरकारी सूचना तभी शामिल होगी जब उसकी संपादकीय जाँच और मंजूरी हो चुकी हो।</p><div id="dailyContent" class="muted">आज का दैनिक बैच लोड हो रहा है…</div><button class="secondary" onclick="loadDailyContent()">दैनिक पोस्ट ताज़ा करें</button></section>
<section class="card" style="margin-top:18px"><h2>स्वचालित सरकारी स्रोत अपडेट</h2><p class="muted">सरकारी वेबसाइट/नोटिस में बदलाव मिलने पर यहाँ हिंदी समीक्षा-मसौदा दिखेगा। मूल सरकारी स्रोत जाँचने के बाद ही प्रकाशित करें।</p><div id="sourceHealth" class="muted">स्कैन की स्थिति लोड हो रही है…</div><button class="secondary" onclick="loadSourceHealth()">स्रोत स्थिति ताज़ा करें</button><div id="sourceItems">स्कैन से प्राप्त अपडेट लोड हो रहे हैं…</div><button class="secondary" onclick="loadSources()">अपडेट सूची ताज़ा करें</button></section>
<div class="grid" style="margin-top:18px"><section class="card"><h2>नई योजना जोड़ें</h2><form id="f">
<label>योजना का नाम *</label><input name="name" required>
<label>विभाग</label><input name="department">
<label>योजना किसके लिए / उद्देश्य</label><textarea name="purpose"></textarea>
<label>पात्रता</label><textarea name="eligibility"></textarea>
<label>लाभ / राशि</label><textarea name="benefit"></textarea>
<label>जरूरी दस्तावेज</label><textarea name="documents"></textarea>
<label>आवेदन शुरू होने की तारीख</label><input name="opening_date" type="date">
<label>अंतिम तारीख</label><input name="closing_date" type="date">
<label>सरकारी आवेदन / पोर्टल का सीधा लिंक *</label><input name="application_url" type="url" required>
<label>लिंक किस काम का है? (जैसे आवेदन, स्थिति देखें, सरकारी जानकारी)</label><input name="application_link_label" placeholder="सरकारी आवेदन / पोर्टल की जानकारी">
<label>आवेदन कैसे करें? (सरल हिंदी में)</label><textarea name="application_process" placeholder="जैसे: ग्राम पंचायत में दस्तावेज जमा करें..."></textarea>
<p class="muted">सरकारी नोटिस का पूरा पाठ यहाँ कॉपी न करें। तथ्य जाँचकर अपनी सरल हिंदी में समझाएँ।</p>
<label>स्रोत से छोटा मूल अंश (कॉपी जाँच के लिए; पोस्ट में नहीं आएगा) *</label><textarea name="source_reference_text" required placeholder="सरकारी नोटिस का कम-से-कम 8 शब्दों वाला संबंधित अंश यहाँ रखें; पूरा दस्तावेज नहीं।"></textarea>
<label>आधिकारिक स्रोत URL *</label><input name="official_source_url" type="url" required>
<label>स्रोत आखिरी बार कब जाँचा? *</label><input name="source_checked_on" type="date" required>
<button>सेव करें</button></form><p id="notice" class="muted"></p></section>
<section class="card"><h2>योजना सूची</h2><div id="items">लोड हो रहा है…</div></section></div>
<div class="grid" style="margin-top:18px"><section class="card"><h2>Telegram पोस्ट</h2><pre id="tg">योजना चुनें</pre><button class="secondary" onclick="copyText('tg')">कॉपी करें</button><button id="approve" onclick="approve()">सत्यापित / मंजूर करें</button><button id="publish" onclick="publish()">Telegram पर प्रकाशित करें</button></section>
<section class="card"><h2>WhatsApp फॉरवर्ड</h2><pre id="wa">योजना चुनें</pre><button class="secondary" onclick="copyText('wa')">WhatsApp टेक्स्ट कॉपी करें</button><p class="muted">यहाँ से कॉपी करके अपने WhatsApp समूहों में साझा करें।</p></section></div>
<p class="muted">सुरक्षा नियम: अज्ञात जानकारी खाली रखें। केवल आधिकारिक स्रोत जाँचने और मंजूरी देने के बाद ही प्रकाशित करें।</p></main>
<script>
let selected=null;
async function load(){let r=await fetch('/api/schemes'),a=await r.json();document.getElementById('items').innerHTML=a.length?a.map(s=>'<div class="item"><b>'+esc(s.name)+'</b> <span class="status">'+esc(s.status)+'</span><br><span class="muted">#'+s.id+' · '+(s.approved?'मंजूर':'मंजूरी बाकी')+'</span><br><button class="secondary" onclick="choose('+s.id+')">पोस्ट देखें</button></div>').join(''):'अभी कोई योजना नहीं जोड़ी गई।'}
function esc(s){return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
document.getElementById('f').onsubmit=async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));let r=await fetch('/api/schemes',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)});let j=await r.json();document.getElementById('notice').textContent=r.ok?'योजना सेव हुई। ID: '+j.id:JSON.stringify(j);if(r.ok){e.target.reset();load();choose(j.id)}};
async function choose(id){selected=id;let r=await fetch('/api/schemes/'+id+'/posts'),j=await r.json();document.getElementById('tg').textContent=j.telegram;document.getElementById('wa').textContent=j.whatsapp}
async function approve(){if(!selected)return alert('पहले योजना चुनें');let r=await fetch('/api/schemes/'+selected+'/approve',{method:'POST'}),j=await r.json();alert(r.ok?'योजना मंजूर हुई':(j.detail||'त्रुटि'));load()}
async function publish(){if(!selected)return alert('पहले योजना चुनें');let r=await fetch('/api/schemes/'+selected+'/publish',{method:'POST'}),j=await r.json();alert(r.ok?'Telegram पर प्रकाशित हुई। Message ID: '+j.message_id:(j.detail||'त्रुटि'))}
function copyText(id){navigator.clipboard.writeText(document.getElementById(id).textContent)}
async function loadDailyContent(){
 let box=document.getElementById('dailyContent');
 try{
  let r=await fetch('/api/daily-content'),j=await r.json();
  if(!r.ok) throw new Error(j.detail||'दैनिक पोस्ट लोड नहीं हुए');
  if(!j.available){box.textContent='अभी दैनिक बैच नहीं बना है। GitHub Actions में Daily 10+ Hindi content batch चलाएँ।';return}
  let status=j.minimum_published_met?'आज के कम-से-कम '+j.minimum_posts+' पोस्ट प्रकाशित हो चुके हैं':j.minimum_met?'पोस्ट तैयार हैं; प्रकाशित '+(j.published_posts||0)+' / '+j.minimum_posts:'लक्ष्य से '+Math.max(0,j.minimum_posts-j.prepared_posts)+' पोस्ट कम';
  let html='<p><b>बैच की तारीख:</b> '+esc(j.batch_date)+' ('+esc(j.timezone)+')<br><b>तैयार/योग्य पोस्ट:</b> '+esc(j.prepared_posts)+' / न्यूनतम '+esc(j.minimum_posts)+'<br><b>प्रकाशित:</b> '+esc(j.published_posts||0)+' · <b>बाकी तैयार:</b> '+esc(j.ready_posts||0)+' · <b>विफल:</b> '+esc(j.failed_posts||0)+'<br><b>स्थिति:</b> '+esc(status)+'<br><b>मंजूर नए नोटिस:</b> '+esc(j.fresh_approved_notices||0)+' · <b>योजना-आधारित पोस्ट:</b> '+esc(j.evergreen_posts||0)+'<br><b>उपलब्ध अलग पोस्ट प्रारूप:</b> '+esc(j.content_pool_size||0)+' · <b>न्यूनतम लक्ष्य के हिसाब से रोटेशन:</b> '+esc(j.rotation_days_at_minimum||0)+' दिन</p>';
  html+=(j.items||[]).map(x=>{
   let id=esc(x.delivery_id||'');
   return '<div class="item"><b>'+esc(x.title||x.scheme_name_hi||'योजना अपडेट')+'</b> <span class="status">'+esc(x.status||'ready')+'</span><p class="muted">'+esc(x.content_type||'')+' · स्रोत जाँच: '+esc(x.source_checked_on||'')+'<br><a href="'+esc(x.source_url||'#')+'" target="_blank" rel="noopener">आधिकारिक स्रोत खोलें</a></p><details><summary>हिंदी पोस्ट देखें</summary><pre id="daily-post-'+id+'">'+esc(x.telegram_text||'')+'</pre><button class="secondary" onclick="copyText(\'daily-post-'+id+'\')">पोस्ट कॉपी करें</button></details></div>';
  }).join('');
  box.innerHTML=html;
 }catch(e){box.textContent='दैनिक पोस्ट उपलब्ध नहीं: '+e.message}
}
async function loadSourceHealth(){
 let box=document.getElementById('sourceHealth');
 try{
  let r=await fetch('/api/source-health'),j=await r.json();
  if(!r.ok) throw new Error(j.detail||'स्थिति लोड नहीं हुई');
  if(!j.available){box.textContent='अभी तक कोई स्रोत स्कैन रिकॉर्ड उपलब्ध नहीं है।';return}
  let s=j.summary||{}, status=j.status==='healthy'?'सभी स्रोत उपलब्ध':(j.status==='partial'?'कुछ स्रोत उपलब्ध नहीं हैं':(j.status==='stale'?'पिछला स्कैन 36 घंटे से पुराना है':'कोई स्रोत उपलब्ध नहीं'));
  let dateText=j.last_scan_at?new Date(j.last_scan_at).toLocaleString('hi-IN'):'उपलब्ध नहीं';
  let html='<p><b>अंतिम स्कैन:</b> '+esc(dateText)+'<br><b>स्थिति:</b> '+esc(status)+'</p>';
  html+='<p><b>सफल स्रोत:</b> '+esc(s.sources_ok||0)+' / '+esc(s.sources_total||0)+' · <b>विफल:</b> '+esc(s.sources_failed||0)+' · <b>बदले:</b> '+esc(s.changed_sources||0)+' · <b>समीक्षा:</b> '+esc(s.review_candidates||0)+' · <b>OCR PDF:</b> '+esc(s.pdf_ocr_sources||0)+'</p>';
  if((j.fetch_failures||[]).length){
   html+='<details><summary>विफल स्रोत देखें ('+j.fetch_failures.length+')</summary><ul>';
   html+=j.fetch_failures.map(x=>'<li><b>'+esc(x.scheme_id)+'</b> · <a href="'+esc(x.url)+'" target="_blank" rel="noopener">मूल स्रोत</a><br>'+esc(x.error)+'</li>').join('');
   html+='</ul></details>';
  }
  box.innerHTML=html;
 }catch(e){box.textContent='स्रोत स्थिति उपलब्ध नहीं: '+e.message}
}
async function loadSources(){
 let box=document.getElementById('sourceItems');
 try{
  let r=await fetch('/api/source-candidates'),a=await r.json();
  if(!r.ok) throw new Error(a.detail||'लोड नहीं हुआ');
  box.innerHTML=a.length?a.map(x=>{
   let id=esc(x.candidate_id), draft=esc(x.draft_telegram_hi||'');
   let state=x.local_publication_status||'not_published';
   let warning=x.retrieval_method==='reader_proxy'?'यह स्रोत तीसरे पक्ष के रीडर से निकाला गया है; मूल सरकारी पेज स्वयं जाँचें।':'स्रोत सीधे प्राप्त हुआ। फिर भी मूल नोटिस की पुष्टि करें।';
   let f=x.facts||{}, ev=f.evidence_snippets||[], events=x.event_candidates||[];
   let signals=[];
   if(x.source_published_at) signals.push('<b>सरकारी फीड पर प्रकाशित:</b> '+esc(x.source_published_at)+' <span class="muted">(यह किस्त की तारीख नहीं है)</span>');
   if((f.dates_found||[]).length) signals.push('<b>संदर्भ सहित तारीख के संकेत:</b> '+esc(f.dates_found.join(', ')));
   if((f.amounts_found||[]).length) signals.push('<b>संदर्भ सहित राशि के संकेत:</b> '+esc(f.amounts_found.join(', ')));
   if(events.length) signals.push('<b>किस्त अपडेट:</b> '+events.map(e=>esc(e.instalment)+'वीं — '+esc(e.event_type)+(e.event_date?' ('+esc(e.event_date)+')':'')).join('; '));
   let detailed=[...(f.date_evidence||[]),...(f.amount_evidence||[])];
   let allEvidence=[...new Set([...detailed,...ev])];
   let evidence=allEvidence.length?'<ul>'+allEvidence.map(s=>'<li>'+esc(s)+'</li>').join('')+'</ul>':'<p class="muted">कोई स्पष्ट तथ्य-अंश स्वचालित रूप से नहीं मिला।</p>';
   let actionUrl=x.beneficiary_status_url||x.action_url||'', actionLabel=x.beneficiary_status_label_hi||x.action_label_hi||'सरकारी सेवा खोलें';
   let links='<a href="'+esc(x.source_url)+'" target="_blank" rel="noopener">मूल सरकारी सूचना खोलें</a>';
   if(actionUrl) links+=' · <a href="'+esc(actionUrl)+'" target="_blank" rel="noopener">'+esc(actionLabel)+'</a>';
   let dailyState=x.daily_publish_approved?'दैनिक बैच के लिए मंजूर':'दैनिक बैच के लिए जाँच बाकी';
   return '<div class="item"><b>'+esc(x.scheme_name_hi||x.scheme_id)+'</b> <span class="status">'+esc(state)+'</span> <span class="status">'+esc(dailyState)+'</span><br><b>'+esc(x.title||'नई सरकारी सूचना')+'</b><p class="muted">'+esc(warning)+'<br>'+links+'</p><details><summary>निकाले गए संकेत और मूल अंश देखें</summary><p>'+signals.join('<br>')+'</p>'+evidence+'</details><textarea id="source-draft-'+id+'" style="min-height:150px">'+draft+'</textarea><label><input id="source-confirm-'+id+'" type="checkbox" style="width:auto"> मैंने मूल सरकारी सूचना, पोस्ट के तथ्य और सरकारी सेवा लिंक जाँच लिए हैं।</label><button class="secondary" onclick="approveSourceForDaily(\''+id+'\')">जाँची हुई पोस्ट को दैनिक बैच में मंजूर करें</button><button onclick="publishSourceCandidate(\''+id+'\')">जाँचा हुआ अपडेट अभी Telegram पर भेजें</button></div>';
  }).join(''):'अभी कोई नया बदला हुआ स्रोत नहीं मिला।';
 }catch(e){box.textContent='स्रोत अपडेट लोड नहीं हुए: '+e.message}
}
async function approveSourceForDaily(id){
 let confirmBox=document.getElementById('source-confirm-'+id);
 if(!confirmBox||!confirmBox.checked){alert('पहले मूल सरकारी सूचना और पोस्ट के तथ्य जाँचें।');return}
 let textValue=document.getElementById('source-draft-'+id).value.trim();
 let checkedOn=new Date().toLocaleDateString('en-CA',{timeZone:'Asia/Kolkata'});
 let r=await fetch('/api/source-candidates/'+id+'/daily-approval',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({telegram_text:textValue,editorially_checked_on:checkedOn,confirmed_official_source:true})});
 let j=await r.json();
 alert(r.ok?'दैनिक बैच के लिए मंजूर। अगली बैच-जाँच में शामिल होगा।':(j.detail||'मंजूरी नहीं हुई'));
 if(r.ok){loadSources();loadDailyContent();}
}
async function publishSourceCandidate(id){
 let confirmBox=document.getElementById('source-confirm-'+id);
 if(!confirmBox||!confirmBox.checked){alert('पहले मूल सरकारी सूचना खोलकर तथ्य जाँचें।');return}
 let textValue=document.getElementById('source-draft-'+id).value.trim();
 let r=await fetch('/api/source-candidates/'+id+'/publish',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({telegram_text:textValue,confirmed_official_source:true})});
 let j=await r.json();
 alert(r.ok?'Telegram पर प्रकाशित हुआ। Message ID: '+j.message_id:(j.detail||'प्रकाशन में त्रुटि'));
 if(r.ok)loadSources();
}
load();
loadSourceHealth();
loadSources();
loadDailyContent();
</script></html>""")
