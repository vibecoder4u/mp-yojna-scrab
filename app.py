from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from html import escape

import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, HttpUrl

load_dotenv()
DB_PATH = Path(os.getenv("DATABASE_PATH", "data/mp_yojana.db"))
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
 FOREIGN KEY(scheme_id) REFERENCES schemes(id)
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
        yield conn
        conn.commit()
    finally:
        conn.close()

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
    # Unknown values are explicitly labelled rather than guessed.
    def val(key, unknown="आधिकारिक सूचना में उपलब्ध विवरण अभी दर्ज नहीं है"):
        return (s.get(key) or "").strip() or unknown
    window = "आवेदन की तारीखें आधिकारिक स्रोत से पुष्टि के बाद जोड़ी जाएँगी।"
    if s.get("opening_date") or s.get("closing_date"):
        window = f"शुरू: {s.get('opening_date') or 'पुष्टि बाकी'} | अंतिम तारीख: {s.get('closing_date') or 'निर्धारित नहीं / पुष्टि बाकी'}"
    telegram = (
        f"📢 {s['name']}\n\n"
        f"किसके लिए: {val('purpose')}\n"
        f"पात्रता: {val('eligibility')}\n"
        f"लाभ: {val('benefit')}\n"
        f"जरूरी दस्तावेज: {val('documents')}\n"
        f"आवेदन अवधि: {window}\n\n"
        f"आवेदन लिंक: {s.get('application_url') or 'आधिकारिक आवेदन लिंक अभी दर्ज नहीं है'}\n"
        f"आधिकारिक स्रोत: {s['official_source_url']}\n"
        f"स्रोत जाँच: {s.get('source_checked_on') or 'अभी दर्ज नहीं'}\n\n"
        "⚠️ आवेदन करने से पहले आधिकारिक पोर्टल पर नवीनतम सूचना अवश्य जाँचें।"
    )
    whatsapp = (
        f"📢 *{s['name']}*\n"
        f"किसके लिए: {val('purpose')}\n"
        f"पात्रता: {val('eligibility')}\n"
        f"लाभ: {val('benefit')}\n"
        f"दस्तावेज: {val('documents')}\n"
        f"आवेदन अवधि: {window}\n"
        f"लिंक: {s.get('application_url') or 'अभी पुष्टि बाकी'}\n"
        f"स्रोत: {s['official_source_url']}\n"
        "आवेदन से पहले आधिकारिक सूचना जाँचें।"
    )
    return telegram, whatsapp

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
            """INSERT INTO schemes(name,department,purpose,eligibility,benefit,documents,opening_date,closing_date,application_url,official_source_url,source_checked_on,status,created_at,updated_at)
            VALUES(:name,:department,:purpose,:eligibility,:benefit,:documents,:opening_date,:closing_date,:application_url,:official_source_url,:source_checked_on,:status,:now,:now)""",
            {**data, "now": now},
        )
        return {"id": cur.lastrowid, "saved": True}

@app.get("/api/schemes")
def list_schemes():
    with db() as conn:
        rows = conn.execute("SELECT * FROM schemes ORDER BY updated_at DESC").fetchall()
        return [scheme_dict(r) for r in rows]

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
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": tg, "disable_web_page_preview": False},
            timeout=20,
        )
        if not response.ok:
            raise HTTPException(502, f"Telegram API error: {response.text[:300]}")
        result = response.json().get("result", {})
        msg_id = str(result.get("message_id", ""))
        conn.execute("INSERT INTO publications(scheme_id,platform,message_id,published_at) VALUES(?,?,?,?)",
                     (scheme_id, "telegram", msg_id, datetime.now(timezone.utc).isoformat()))
        return {"published": True, "message_id": msg_id}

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
<main><div class="grid"><section class="card"><h2>नई योजना जोड़ें</h2><form id="f">
<label>योजना का नाम *</label><input name="name" required>
<label>विभाग</label><input name="department">
<label>योजना किसके लिए / उद्देश्य</label><textarea name="purpose"></textarea>
<label>पात्रता</label><textarea name="eligibility"></textarea>
<label>लाभ / राशि</label><textarea name="benefit"></textarea>
<label>जरूरी दस्तावेज</label><textarea name="documents"></textarea>
<label>आवेदन शुरू होने की तारीख</label><input name="opening_date" type="date">
<label>अंतिम तारीख</label><input name="closing_date" type="date">
<label>आवेदन लिंक</label><input name="application_url" type="url">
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
load();
</script></html>""")
