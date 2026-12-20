"""Compose original, concise Hindi scheme posts from verified structured facts.

The source page's raw body is never shown in the post. A short source excerpt
may be supplied only for verbatim-copy detection. Each public fact field must
already be a checked, simplified Hindi summary backed by an official source.
"""
from __future__ import annotations

from datetime import date
import re
from typing import Any
from urllib.parse import urlparse

TEXT_FIELDS = ("name", "purpose", "eligibility", "benefit", "documents", "application_process", "application_link_label")
DEVANAGARI_START, DEVANAGARI_END = 0x0900, 0x097F


def hindi_ratio(value: str) -> float:
    letters = [c for c in value if c.isalpha()]
    if not letters:
        return 1.0
    devanagari = sum(DEVANAGARI_START <= ord(c) <= DEVANAGARI_END for c in letters)
    return devanagari / len(letters)


def _word_tokens(value: str) -> list[str]:
    return re.findall(r"[\u0900-\u097f]+|[a-z]+|\d+", value.lower(), re.IGNORECASE)


def hindi_review_issues(scheme: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    if not (scheme.get("name") or "").strip():
        issues.append("योजना का नाम दर्ज नहीं है")
    for field in TEXT_FIELDS:
        value = str(scheme.get(field) or "").strip()
        if value and hindi_ratio(value) < 0.35:
            issues.append(f"{field} का विवरण सरल हिंदी में लिखें")
    source_excerpt = str(scheme.get("source_reference_text") or "").strip()
    if len(_word_tokens(source_excerpt)) < 8:
        issues.append("कॉपी-जाँच के लिए सरकारी स्रोत का कम-से-कम 8 शब्दों वाला छोटा अंश दर्ज करें")
    return issues


def copied_phrase_issues(scheme: dict[str, Any], min_words: int = 8) -> list[str]:
    """Flag long exact word sequences shared with supplied source reference text.

    This catches verbatim copying, not every possible close paraphrase. A human
    review is still required for meaning and quality.
    """
    source = str(scheme.get("source_reference_text") or "").lower()
    if not source.strip():
        return []
    token_re = re.compile(r"[\u0900-\u097f]+|[a-z]+|\d+", re.IGNORECASE)
    source_tokens = token_re.findall(source)
    if len(source_tokens) < min_words:
        return []
    source_windows = {
        tuple(source_tokens[i:i + min_words])
        for i in range(len(source_tokens) - min_words + 1)
    }
    issues: list[str] = []
    for field in TEXT_FIELDS:
        value = str(scheme.get(field) or "").lower()
        tokens = _word_tokens(value)
        if any(tuple(tokens[i:i + min_words]) in source_windows
               for i in range(max(0, len(tokens) - min_words + 1))):
            issues.append(f"{field} में सरकारी स्रोत से लगातार {min_words} या अधिक शब्द मिलते हैं; अपनी भाषा में दोबारा लिखें")
    return issues


def _validated_date(value: str | None, field: str) -> date | None:
    if not value:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} की तारीख YYYY-MM-DD प्रारूप में सही दर्ज करें") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} की तारीख YYYY-MM-DD प्रारूप में सही दर्ज करें")
    return parsed


def _date_hi(value: str | None) -> str:
    parsed = _validated_date(value, "आवेदन")
    return parsed.strftime("%d-%m-%Y") if parsed else ""


def _safe_http_url(value: str | None) -> bool:
    """Accept HTTPS links on official government domains only."""
    if not value:
        return False
    parsed = urlparse(value.strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    official_host = (
        host.endswith(".gov.in")
        or host.endswith(".nic.in")
        or host.endswith(".mpdage.org")
    )
    return parsed.scheme == "https" and official_host


def _value(scheme: dict[str, Any], field: str) -> str:
    return str(scheme.get(field) or "").strip()


def render_hindi_posts(scheme: dict[str, Any]) -> tuple[str, str]:
    """Return Telegram and WhatsApp copy using only editorially-curated fields."""
    issues = hindi_review_issues(scheme) + copied_phrase_issues(scheme)
    if issues:
        raise ValueError("; ".join(issues))

    opening_date = _validated_date(_value(scheme, "opening_date"), "आवेदन शुरू")
    closing_date = _validated_date(_value(scheme, "closing_date"), "अंतिम तारीख")
    _validated_date(_value(scheme, "source_checked_on"), "स्रोत जाँच")
    if opening_date and closing_date and closing_date < opening_date:
        raise ValueError("आवेदन की अंतिम तारीख, शुरू होने की तारीख से पहले नहीं हो सकती")

    source_url = _value(scheme, "official_source_url")
    action_url = _value(scheme, "application_url")
    if not _safe_http_url(source_url):
        raise ValueError("मूल सरकारी सूचना का सही HTTPS लिंक जरूरी है")
    if not _safe_http_url(action_url):
        raise ValueError("सरकारी आवेदन/पोर्टल/सेवा का सही HTTPS लिंक जरूरी है")

    purpose = _value(scheme, "purpose") or "इस योजना का उद्देश्य आधिकारिक विवरण से अभी संक्षेप में दर्ज नहीं है।"
    eligibility = _value(scheme, "eligibility") or "पात्रता की पूरी शर्तें सरकारी सूचना में देखें।"
    benefit = _value(scheme, "benefit") or "लाभ की राशि/विवरण की पुष्टि सरकारी सूचना से करें।"
    documents = _value(scheme, "documents") or "जरूरी दस्तावेज योजना की आधिकारिक सूचना में देखें।"
    process = _value(scheme, "application_process") or "आवेदन का सही तरीका सरकारी पोर्टल या संबंधित कार्यालय से जाँचें।"

    opening = _date_hi(_value(scheme, "opening_date"))
    closing = _date_hi(_value(scheme, "closing_date"))
    if opening and closing:
        period = f"आवेदन शुरू: {opening}\nआवेदन की अंतिम तारीख: {closing}"
    elif opening:
        period = f"आवेदन शुरू: {opening}\nअंतिम तारीख की आधिकारिक पुष्टि अभी दर्ज नहीं है।"
    elif closing:
        period = f"अंतिम तारीख: {closing}\nआवेदन शुरू होने की तारीख की पुष्टि सरकारी सूचना से करें।"
    else:
        period = "नई आवेदन अवधि की तारीख की आधिकारिक पुष्टि अभी दर्ज नहीं है। केवल पोर्टल खुलने से आवेदन खुले होने की पुष्टि नहीं होती।"

    action_label = _value(scheme, "application_link_label") or "सरकारी पोर्टल / आवेदन की जानकारी"
    checked = _value(scheme, "source_checked_on") or "तारीख दर्ज नहीं"

    telegram = (
        f"📢 { _value(scheme, 'name') }\n\n"
        f"📌 इस योजना का मकसद\n{purpose}\n\n"
        f"👥 कौन पात्र हो सकता है?\n{eligibility}\n\n"
        f"💰 क्या लाभ मिलता है?\n{benefit}\n\n"
        f"📄 कौन-से दस्तावेज चाहिए?\n{documents}\n\n"
        f"📝 आवेदन कैसे करें?\n{process}\n\n"
        f"📅 आवेदन की तारीखें\n{period}\n\n"
        f"🔗 {action_label}: {action_url}\n"
        f"📄 मूल सरकारी सूचना: {source_url}\n"
        f"जाँच की तारीख: {checked}\n\n"
        "⚠️ आवेदन करने से पहले लिंक पर उपलब्ध ताजा निर्देश जरूर पढ़ें। किसी एजेंट को बिना रसीद पैसे न दें।"
    )

    whatsapp = (
        f"📢 *{_value(scheme, 'name')}*\n"
        f"*किसलिए:* {purpose}\n"
        f"*पात्रता:* {eligibility}\n"
        f"*लाभ:* {benefit}\n"
        f"*दस्तावेज:* {documents}\n"
        f"*आवेदन:* {process}\n"
        f"*तारीखें:* {period}\n"
        f"🔗 {action_label}: {action_url}\n"
        f"📄 *सरकारी सूचना:* {source_url}\n"
        f"*जाँच की तारीख:* {checked}\n"
        "आवेदन से पहले सरकारी सूचना में ताजा निर्देश जाँचें।"
    )
    return telegram, whatsapp
