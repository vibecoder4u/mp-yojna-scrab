"""Reusable extractor for official government scheme pages and notices.

Direct HTTPS is always attempted first with certificate verification enabled.
If a portal blocks automated requests or has an incompatible edge/TLS setup,
the optional Jina Reader fallback fetches the *official HTTPS URL* and returns
readable text. Proxy-fetched records are always marked review-only.

The scanner stores fingerprints and short evidence excerpts, never whole
government pages. A first successful scan establishes a baseline; only later
content changes create review candidates.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any
from urllib.parse import quote, urljoin, urlparse

import requests
import xml.etree.ElementTree as ET

try:
    from pypdf import PdfReader
except ImportError:  # PDF extraction remains optional for local minimal installs.
    PdfReader = None  # type: ignore[assignment,misc]

try:
    import fitz  # PyMuPDF: render scanned PDF pages for OCR.
except ImportError:
    fitz = None  # type: ignore[assignment]

try:
    import pytesseract
except ImportError:
    pytesseract = None  # type: ignore[assignment]

try:
    from PIL import Image
except ImportError:
    Image = None  # type: ignore[assignment,misc]

REGISTRY_DEFAULT = Path("data/official_sources.json")
STATE_DEFAULT = Path("data/source_monitor_state.json")
QUEUE_DEFAULT = Path("data/source_review_queue.json")
SCHEME_EVENT_STATE_PATH = Path("data/scheme_event_alert_state.json")
PMKISAN_BASELINE_PATH = Path("data/pmkisan_monitor_state.json")
READER_BASE = "https://r.jina.ai/"
USER_AGENT = "MPYojana-Official-Source-Extractor/1.0"
ALLOWED_SUFFIXES = (".gov.in", ".nic.in", ".mpdage.org")
MAX_SOURCE_BYTES = 15 * 1024 * 1024
MAX_EVIDENCE = 10
MAX_QUEUE_ITEMS = 250


class SourceFetchError(RuntimeError):
    pass


class _HTMLText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.links: list[str] = []
        self.resources: list[dict[str, str]] = []
        self.headings: list[str] = []
        self.title_parts: list[str] = []
        self._in_title = False
        self._heading_depth = 0
        self._skip_depth = 0
        self._anchor_href = ""
        self._anchor_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag == "a":
            href = next((value for key, value in attrs if key.lower() == "href" and value), None)
            if href:
                self._anchor_href = href.strip()
                self._anchor_text = []
                self.links.append(self._anchor_href)
        if tag in {"script", "style", "noscript", "svg"}:
            self._skip_depth += 1
        if tag == "title":
            self._in_title = True
        if tag in {"h1", "h2", "h3", "h4"}:
            self._heading_depth += 1

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "a" and self._anchor_href:
            label = normalise_text(" ".join(self._anchor_text))
            self.resources.append({"label": label[:240], "url": self._anchor_href})
            self._anchor_href = ""
            self._anchor_text = []
        if tag in {"script", "style", "noscript", "svg"} and self._skip_depth:
            self._skip_depth -= 1
        if tag == "title":
            self._in_title = False
        if tag in {"h1", "h2", "h3", "h4"} and self._heading_depth:
            self._heading_depth -= 1

    def handle_data(self, data: str) -> None:
        value = re.sub(r"\s+", " ", data).strip()
        if not value or self._skip_depth:
            return
        self.parts.append(value)
        if self._in_title:
            self.title_parts.append(value)
        if self._heading_depth:
            self.headings.append(value)
        if self._anchor_href:
            self._anchor_text.append(value)


def normalise_text(value: str) -> str:
    value = unescape(value or "").replace("\x00", " ")
    value = re.sub(r"[\t\r\f\v]+", " ", value)
    value = re.sub(r" *\n *", "\n", value)
    value = re.sub(r" {2,}", " ", value)
    return value.strip()


def is_government_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and bool(host)
        and not parsed.username
        and not parsed.password
        and any(host.endswith(suffix) for suffix in ALLOWED_SUFFIXES)
    )


def _extract_html(raw: str) -> tuple[str, str, list[str], list[str], list[dict[str, str]]]:
    parser = _HTMLText()
    parser.feed(raw)
    parser.close()
    title = " ".join(parser.title_parts).strip()
    headings = [normalise_text(x) for x in parser.headings if normalise_text(x)]
    text = normalise_text("\n".join(parser.parts))
    resources = [
        item for item in parser.resources
        if _resource_kind(item.get("label", ""), item.get("url", ""))
    ]
    return title, text, headings, parser.links, resources


def _markdown_resources(text: str) -> list[dict[str, str]]:
    resources: list[dict[str, str]] = []
    for match in re.finditer(r"\[([^\]]{1,240})\]\((https?://[^)\s]+)\)", text):
        label = normalise_text(match.group(1))
        url = match.group(2).rstrip(".,;")
        resources.append({"label": label, "url": url})
    return resources


def _extract_feed(xml_text: str) -> tuple[str, str, list[dict[str, str]]]:
    """Parse RSS 2.0 / Atom entries into readable evidence and linked notices."""
    root = ET.fromstring(xml_text)
    channel_title = ""
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1].lower() == "title" and node.text:
            channel_title = normalise_text(node.text)
            break
    entries: list[dict[str, str]] = []
    item_nodes = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "item"]
    if not item_nodes:
        item_nodes = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "entry"]
    for node in item_nodes:
        values: dict[str, str] = {}
        link = ""
        for child in list(node):
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag == "link":
                link = child.attrib.get("href") or (child.text or "").strip()
            elif tag in {"title", "description", "summary", "content", "pubdate", "published", "updated", "date"}:
                values[tag] = normalise_text(" ".join(child.itertext()))
        title = values.get("title", "")
        description = values.get("description") or values.get("summary") or values.get("content", "")
        published = values.get("pubdate") or values.get("published") or values.get("updated") or values.get("date", "")
        if title or description or link:
            entries.append({
                "title": title[:300],
                "description": description[:1500],
                "link": link,
                "published_at": published[:100],
            })
    lines = [channel_title] if channel_title else []
    for item in entries:
        lines.append(" ".join(x for x in (item["title"], item["description"], item["published_at"], item["link"]) if x))
    return channel_title, normalise_text("\n".join(lines)), entries


def _resources_from_text(text: str, links: list[str] | None = None) -> list[dict[str, str]]:
    resources = _markdown_resources(text)
    known = {item["url"] for item in resources}
    for url in links or []:
        cleaned = url.rstrip(".,;")
        if cleaned.startswith("https://") and cleaned not in known:
            resources.append({"label": "", "url": cleaned})
            known.add(cleaned)
    return resources


def _extract_pdf(raw: bytes) -> tuple[str, str, list[str], bool]:
    """Extract selectable PDF text, then OCR scanned pages when tools exist.

    OCR is deliberately bounded to 25 pages. The workflow installs Hindi and
    English Tesseract language packs. A failure is explicit; we never publish
    a blank/guessed interpretation of a scanned document.
    """
    if PdfReader is None:
        raise SourceFetchError("PDF received but pypdf is not installed")
    try:
        reader = PdfReader(io.BytesIO(raw), strict=False)
        pdf_pages = list(reader.pages[:80])
        pages: list[str] = []
        ocr_page_indexes: list[int] = []
        for index, page in enumerate(pdf_pages):
            page_text = page.extract_text(extraction_mode="layout") or page.extract_text() or ""
            pages.append(page_text)
            if len(normalise_text(page_text)) < 45:
                ocr_page_indexes.append(index)
        text = normalise_text("\n".join(pages))
        if not ocr_page_indexes:
            if not text:
                raise SourceFetchError("PDF contains no readable text")
            return "", text, [], False

        if fitz is None or pytesseract is None or Image is None:
            if text:
                return "", text, [], False
            raise SourceFetchError(
                "PDF is scanned and OCR dependencies are unavailable; install PyMuPDF, Pillow and pytesseract"
            )

        ocr_pages: list[str] = []
        try:
            rendered = fitz.open(stream=raw, filetype="pdf")
            for index in ocr_page_indexes[:25]:
                if index >= len(rendered):
                    continue
                page = rendered[index]
                pixmap = page.get_pixmap(matrix=fitz.Matrix(1.8, 1.8), alpha=False)
                image = Image.open(io.BytesIO(pixmap.tobytes("png")))
                # Hindi + English is important for MP and central notices.
                # The GitHub workflow installs both language packs.
                page_text = pytesseract.image_to_string(image, lang="hin+eng", config="--psm 6")
                if normalise_text(page_text):
                    ocr_pages.append(page_text)
            rendered.close()
        except Exception as exc:
            if text:
                return "", text, [], False
            raise SourceFetchError(f"Scanned PDF OCR failed: {exc}") from exc

        combined = normalise_text("\n".join(pages + ocr_pages))
        if len(combined) < 30:
            raise SourceFetchError("PDF contains no selectable text and OCR returned no readable text")
        return "", combined, [], bool(ocr_pages)
    except SourceFetchError:
        raise
    except Exception as exc:
        raise SourceFetchError(f"Could not parse PDF: {exc}") from exc


def _decode_text_response(response: Any, raw: bytes, content_type: str) -> str:
    """Decode Hindi/English government pages without trusting Requests' Latin-1 default."""
    declared = re.search(r"charset\s*=\s*['\" ]?([A-Za-z0-9._-]+)", content_type, re.I)
    if declared:
        try:
            return raw.decode(declared.group(1), errors="replace")
        except LookupError:
            pass
    # UTF-8 is the normal encoding for current Indian government portals.
    # Only use a detector/response fallback when the bytes are not valid UTF-8.
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        detected = getattr(response, "apparent_encoding", None) or getattr(response, "encoding", None) or "utf-8"
        try:
            return raw.decode(detected, errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")


def _decode_response(response: Any, original_url: str, retrieval_method: str) -> dict[str, Any]:
    response.raise_for_status()
    final_url = getattr(response, "url", original_url) or original_url
    if retrieval_method == "direct" and not is_government_url(final_url):
        raise SourceFetchError(f"Government source redirected to an unapproved host: {final_url}")
    raw = response.content
    if len(raw) > MAX_SOURCE_BYTES:
        raise SourceFetchError(f"Source exceeds {MAX_SOURCE_BYTES // (1024 * 1024)} MB limit")
    content_type = str(getattr(response, "headers", {}).get("Content-Type", "")).lower()
    is_pdf = (
        "application/pdf" in content_type
        or original_url.lower().split("?", 1)[0].endswith(".pdf")
        or raw[:5] == b"%PDF-"
    )
    resources: list[dict[str, str]] = []
    feed_entries: list[dict[str, str]] = []
    if is_pdf:
        title, text, headings, ocr_used = _extract_pdf(raw)
        links = []
        kind = "pdf_ocr" if ocr_used else "pdf"
    else:
        decoded = _decode_text_response(response, raw, content_type)
        looks_like_feed = bool(
            re.search(r"<(?:rss|feed)\b", decoded[:3000], re.I)
            or ("rss" in content_type and "html" not in content_type)
        )
        if looks_like_feed:
            try:
                title, text, feed_entries = _extract_feed(decoded)
            except ET.ParseError as exc:
                raise SourceFetchError(f"XML/RSS source is malformed: {exc}") from exc
            headings = []
            links = [item["link"] for item in feed_entries if item.get("link")]
            resources = [{"label": item["title"], "url": item["link"], "resource_type": "feed_entry"}
                         for item in feed_entries if item.get("link")]
            kind = "rss" if feed_entries else "xml"
        elif "html" in content_type or re.search(r"<(?:!doctype\s+html|html|body|head)\b", decoded, re.I):
            title, text, headings, links, resources = _extract_html(decoded)
            kind = "html"
        else:
            title, text, headings = "", normalise_text(decoded), []
            links = re.findall(r"https?://[^\s)\]>]+", text)
            resources = _resources_from_text(text, links)
            kind = "text"
    if len(text) < 30:
        raise SourceFetchError("Source returned too little readable text")
    return {
        "source_url": original_url,
        "final_url": final_url,
        "title": title,
        "text": text,
        "headings": headings,
        "links": links,
        "resources": resources,
        "feed_entries": feed_entries,
        "kind": kind,
        "retrieval_method": retrieval_method,
        "content_type": content_type,
    }


def fetch_source(url: str, *, session: Any = requests, allow_reader_fallback: bool = True) -> dict[str, Any]:
    """Fetch an official URL; direct TLS first, trusted-reader fallback second."""
    if not is_government_url(url):
        raise SourceFetchError(f"Refusing non-government or non-HTTPS URL: {url}")
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; MPYojanaBot/1.0; +https://github.com/vibecoder4u/mp-yojna-scrab)",
        "Accept": "text/html,application/xhtml+xml,application/pdf,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "hi-IN,hi;q=0.9,en-IN;q=0.8,en;q=0.7",
    }
    direct_error: Exception | None = None
    try:
        try:
            response = session.get(url, headers=headers, timeout=(10, 35), allow_redirects=True)
        except requests.exceptions.SSLError:
            # Retry certificate-chain failures with Ubuntu's system CA bundle.
            # TLS verification remains enabled; never use verify=False.
            system_ca = Path("/etc/ssl/certs/ca-certificates.crt")
            if not system_ca.exists():
                raise
            response = session.get(
                url, headers=headers, timeout=(10, 35), allow_redirects=True,
                verify=str(system_ca),
            )
        return _decode_response(response, url, "direct")
    except Exception as exc:
        direct_error = exc

    if not allow_reader_fallback:
        raise SourceFetchError(f"Direct fetch failed: {direct_error}") from direct_error

    # Jina Reader is only a transport/extraction fallback. It must fetch the
    # original HTTPS URL; the record remains review-only and links to source_url.
    reader_url = READER_BASE + quote(url, safe=":/?=&%#@")
    try:
        proxy_response = session.get(
            reader_url,
            headers={"User-Agent": USER_AGENT, "Accept": "text/plain"},
            timeout=(10, 45),
            allow_redirects=True,
        )
        proxy_response.raise_for_status()
        final_url = getattr(proxy_response, "url", reader_url) or reader_url
        if urlparse(final_url).hostname not in {"r.jina.ai", "www.r.jina.ai"}:
            raise SourceFetchError(f"Reader fallback redirected to an unexpected host: {final_url}")
        text = normalise_text(proxy_response.text)
        # Reader output usually starts with Title/URL Source/Markdown Content.
        if len(text) < 80:
            raise SourceFetchError("Reader fallback returned too little readable text")
        title_match = re.search(r"(?im)^Title:\s*(.+)$", text)
        title = title_match.group(1).strip() if title_match else ""
        if title.lower().startswith(("url source:", "http://", "https://")):
            title = ""
        text = re.sub(r"(?im)^(Title|URL Source|Markdown Content):.*$", "", text).strip()
        links = re.findall(r"https?://[^\s)\]>]+", text)
        resources = _resources_from_text(text, links)
        return {
            "source_url": url,
            "final_url": url,
            "title": title,
            "text": text,
            "headings": [],
            "links": links,
            "resources": resources,
            "feed_entries": [],
            "kind": "reader_text",
            "retrieval_method": "reader_proxy",
            "content_type": "text/plain",
            "direct_error": str(direct_error)[:500],
        }
    except Exception as proxy_error:
        raise SourceFetchError(
            f"Direct fetch failed ({direct_error}); reader fallback failed ({proxy_error})"
        ) from proxy_error


def load_json_object(path: Path, default: dict[str, Any] | None = None) -> dict[str, Any]:
    if not path.exists():
        return dict(default or {})
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot safely read JSON file {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"{path} must contain a JSON object")
    return value


def atomic_write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def collect_registry_sources(registry_path: Path) -> list[dict[str, str]]:
    registry = load_json_object(registry_path)
    sources: dict[str, dict[str, str]] = {}
    for scheme in registry.get("schemes", []):
        if not isinstance(scheme, dict):
            continue
        scheme_id = str(scheme.get("id") or "unknown")
        candidates = [scheme.get("scheme_info_url"), scheme.get("application_or_service_url"), *scheme.get("sources", [])]
        for url in candidates:
            if not isinstance(url, str) or not url.strip() or not is_government_url(url):
                continue
            sources[url] = {
                "url": url,
                "scheme_id": scheme_id,
                "scheme_name": str(scheme.get("name_hi") or scheme_id),
                "action_url": str(scheme.get("application_or_service_url") or ""),
                "action_label_hi": str(scheme.get("action_label_hi") or "सरकारी सेवा / जानकारी देखें"),
                "beneficiary_status_url": str(scheme.get("beneficiary_status_url") or ""),
                "beneficiary_status_label_hi": str(scheme.get("beneficiary_status_label_hi") or "लाभार्थी स्थिति देखें"),
            }
    for item in registry.get("discovery_sources", []):
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        if isinstance(url, str) and is_government_url(url):
            sources.setdefault(url, {
                "url": url,
                "scheme_id": "discovery",
                "scheme_name": str(item.get("name_hi") or "योजना खोज स्रोत"),
            })
    return sorted(sources.values(), key=lambda item: (item["scheme_id"], item["url"]))


_KEYWORDS = re.compile(
    r"install?ment|kist|किस्त|notification|press release|अधिसूचना|सूचना|"
    r"application|registration|आवेदन|पंजीयन|पंजीकरण|last date|deadline|अंतिम तिथि|अंतिम तारीख|"
    r"benefit|लाभ|amount|राशि|सहायता|मिलेगा|दी जाएगी|प्रदान|eligib|पात्रता|e-?kyc|ई-केवाईसी|released|जारी|extension|विस्तार|"
    r"guideline|दिशा.?निर्देश|संशोधन|परिवर्तन|नई योजना|new scheme",
    re.I,
)
_AMOUNT = re.compile(r"(?:₹|Rs\.?|INR)\s*(?:\d{1,3}(?:,\d{2,3})+|\d{3,})(?:\.\d{1,2})?", re.I)
_MONEY_CONTEXT = re.compile(r"benefit|amount|financial|assistance|subsidy|instal+ment|installment|farmer|per farmer|each farmer|monthly|annually|प्रति किसान|प्रति माह|प्रति वर्ष|किसान|राशि|लाभ|सहायता|अनुदान|किस्त|भुगतान|पेंशन", re.I)
_DATE_CONTEXT = re.compile(r"date|deadline|last date|due|release|released|payment|instal+ment|installment|किस्त|तारीख|दिनांक|अंतिम|आवेदन|जारी|भुगतान|आरंभ|शुरू", re.I)
_DATE_PATTERNS = (
    re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?,?\s+(20\d{2})\b", re.I),
    re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](20\d{2})\b"),
    re.compile(r"(?<!\d)(\d{1,2})\s+(जनवरी|फरवरी|मार्च|अप्रैल|मई|जून|जुलाई|अगस्त|सितंबर|सितम्बर|अक्टूबर|नवंबर|नवम्बर|दिसंबर|दिसम्बर)\s+(20\d{2})"),
)
_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    "जनवरी": 1, "फरवरी": 2, "मार्च": 3, "अप्रैल": 4, "मई": 5, "जून": 6,
    "जुलाई": 7, "अगस्त": 8, "सितंबर": 9, "सितम्बर": 9, "अक्टूबर": 10,
    "नवंबर": 11, "नवम्बर": 11, "दिसंबर": 12, "दिसम्बर": 12,
}


def _normalise_digits(value: str) -> str:
    return value.translate(str.maketrans("०१२३४५६७८९", "0123456789"))


def extract_dates(text: str) -> list[str]:
    text = _normalise_digits(text)
    dates: list[str] = []
    for pattern in _DATE_PATTERNS:
        for match in pattern.finditer(text):
            try:
                if pattern is _DATE_PATTERNS[1]:
                    day, month, year = map(int, match.groups())
                else:
                    day = int(match.group(1))
                    month = _MONTHS.get(match.group(2).lower(), 0)
                    year = int(match.group(3))
                if month:
                    value = date(year, month, day).isoformat()
                    if value not in dates:
                        dates.append(value)
            except (ValueError, TypeError):
                continue
    return dates


def split_sentences(text: str) -> list[str]:
    # Include Hindi danda and common government notice punctuation.
    parts = re.split(r"(?<=[.!?।])\s+|\n+", text)
    return [normalise_text(part) for part in parts if len(normalise_text(part)) >= 30]


def extract_facts(text: str) -> dict[str, Any]:
    sentences = split_sentences(text)
    relevant = [s for s in sentences if _KEYWORDS.search(s)]
    amount_sentences = [s for s in relevant if _MONEY_CONTEXT.search(s) and _AMOUNT.search(s)]
    date_sentences = [s for s in relevant if _DATE_CONTEXT.search(s) and extract_dates(s)]
    amounts = list(dict.fromkeys(
        match.group(0).strip()
        for sentence in amount_sentences
        for match in _AMOUNT.finditer(sentence)
    ))
    dates = list(dict.fromkeys(
        value for sentence in date_sentences for value in extract_dates(sentence)
    ))
    return {
        "dates_found": dates[:20],
        "date_evidence": [s[:450] for s in date_sentences[:8]],
        "amounts_found": amounts[:20],
        "amount_evidence": [s[:450] for s in amount_sentences[:8]],
        "eligibility_evidence": [s[:450] for s in relevant if re.search(r"eligib|पात्र|योग्य|कौन आवेदन|कौन लाभ", s, re.I)][:5],
        "benefit_evidence": [s[:450] for s in relevant if re.search(r"benefit|लाभ|राशि|सहायता|मिलेगा|दी जाएगी|प्रदान|रुपये|₹|INR", s, re.I)][:5],
        "deadline_evidence": [s[:450] for s in relevant if re.search(r"last date|deadline|अंतिम तिथि|अंतिम तारीख|तक आवेदन", s, re.I)][:5],
        "application_evidence": [s[:450] for s in relevant if re.search(r"application|apply|registration|आवेदन|पंजीयन|पंजीकरण", s, re.I)][:5],
        "evidence_snippets": [s[:450] for s in relevant[:MAX_EVIDENCE]],
    }


def build_hindi_draft(
    scheme_name: str,
    source_url: str,
    facts: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    action_url: str = "",
    action_label_hi: str = "सरकारी सेवा / जानकारी देखें",
    beneficiary_status_url: str = "",
    beneficiary_status_label_hi: str = "लाभार्थी स्थिति देखें",
) -> str:
    """Build a cautious Hindi review draft without copying source paragraphs."""
    if events:
        try:
            from pmkisan_instalment_monitor import format_hindi_alert
            draft = format_hindi_alert(events[0])
            if beneficiary_status_url:
                draft += f"\n{beneficiary_status_label_hi}: {beneficiary_status_url}"
            elif action_url:
                draft += f"\n{action_label_hi}: {action_url}"
            return draft + "\n\n⚠️ स्वचालित मसौदा: मूल सरकारी सूचना खोलकर तारीख और घोषणा की पुष्टि के बाद ही प्रकाशित करें।"
        except Exception:
            pass

    lines = [
        f"📢 {scheme_name}",
        "",
        "योजना से संबंधित एक सरकारी पेज/नोटिस में बदलाव मिला है।",
        "इससे अपने-आप यह साबित नहीं होता कि आवेदन खुले हैं या लाभ/किस्त की नई घोषणा हुई है।",
    ]
    if facts.get("eligibility_evidence"):
        lines.append("\n👥 पात्रता से जुड़ा अंश समीक्षा के लिए उपलब्ध है।")
    if facts.get("benefit_evidence") or facts.get("amount_evidence"):
        lines.append("\n🎁 लाभ/राशि से जुड़ा अंश समीक्षा के लिए उपलब्ध है।")
    if facts.get("deadline_evidence") or facts.get("date_evidence"):
        lines.append("\n📅 तारीख/अंतिम तिथि से जुड़ा अंश समीक्षा के लिए उपलब्ध है।")
    if facts.get("application_evidence"):
        lines.append("\n📝 आवेदन/पंजीयन से जुड़ा अंश समीक्षा के लिए उपलब्ध है।")
    lines.extend([
        "",
        f"🔗 मूल सरकारी सूचना: {source_url}",
    ])
    # A scheme may use the same URL for both beneficiary status and service
    # access. Print each distinct destination once.
    seen_service_urls: set[str] = set()
    for label, url in (
        (action_label_hi, action_url),
        (beneficiary_status_label_hi, beneficiary_status_url),
    ):
        if url and url not in seen_service_urls:
            lines.append(f"🔗 {label}: {url}")
            seen_service_urls.add(url)
    lines.extend([
        "",
        "⚠️ यह स्वचालित समीक्षा-मसौदा है। कोई तारीख, राशि या आवेदन-स्थिति लिखने से पहले मूल आदेश/नोटिस खोलकर उसका संदर्भ जाँचें।",
    ])
    return "\n".join(lines)


def _initial_pmkisan_instalment(path: Path = PMKISAN_BASELINE_PATH) -> int:
    if not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return max(0, int(data.get("latest_confirmed_instalment", data.get("baseline", {}).get("instalment", 0))))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 0


def record_new_pmkisan_events(
    events: list[dict[str, Any]],
    state: dict[str, Any],
    source_url: str,
    detected_at: str,
) -> list[dict[str, Any]]:
    """Filter out the baseline/repeated instalments while allowing a later released update."""
    latest = int(state.get("pmkisan_latest_confirmed_instalment", 0))
    seen = state.setdefault("pmkisan_seen_events", {})
    result: list[dict[str, Any]] = []
    for event in events:
        number = int(event["instalment"])
        if number <= latest:
            continue
        event_type = str(event.get("event_type") or "")
        event_date = str(event.get("event_date") or "")
        key = f"{number}:{event_type}:{event_date}"
        if key in seen:
            continue
        seen[key] = {
            "instalment": number,
            "event_type": event_type,
            "event_date": event_date or None,
            "source_url": source_url,
            "detected_at": detected_at,
        }
        result.append(event)
        if event_type == "released":
            latest = max(latest, number)
            state["pmkisan_latest_confirmed_instalment"] = latest
    return result


def _is_recent_feed_entry(published_at: str, checked_at: str, *, max_age_days: int = 45) -> bool:
    """Treat a feed item as new only when its own publication date is recent."""
    if not published_at:
        return False
    try:
        published = parsedate_to_datetime(published_at)
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        checked = datetime.fromisoformat(checked_at)
        age_seconds = (checked - published.astimezone(timezone.utc)).total_seconds()
        return -86400 <= age_seconds <= max_age_days * 86400
    except (TypeError, ValueError, OverflowError):
        return False


def _candidate_key(url: str, fingerprint: str) -> str:
    return hashlib.sha256(f"{url}\n{fingerprint}".encode("utf-8")).hexdigest()


_NOTICE_LINK = re.compile(
    r"press.?release|notification|notices?|circular|government.?order|office.?order|"
    r"gazette|announcement|latest.?news|what.?s.?new|download.?notice|"
    r"instal+ment|installment|kist|"
    r"प्रेस विज्ञप्ति|अधिसूचना|परिपत्र|शासन.?आदेश|कार्यालय.?आदेश|नोटिस|सूचना|घोषणा|किस्त",
    re.I,
)


def _resource_kind(label: str, url: str) -> str | None:
    path = urlparse(url).path.lower()
    # Images, stylesheets, scripts and media are page assets, not scheme notices.
    if path.endswith((
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
        ".css", ".js", ".map", ".woff", ".woff2", ".ttf", ".mp4", ".mp3",
    )):
        return None
    combined = f"{label} {path}"
    if path.endswith(".pdf"):
        return "linked_pdf"
    if "rss" in path or "feed" in path:
        return "feed"
    if _NOTICE_LINK.search(combined):
        return "official_notice"
    return None



_FEED_SCHEME_TERMS: dict[str, tuple[str, ...]] = {
    "pm-kisan": ("pm-kisan", "pm kisan", "pmkisan", "pradhan mantri kisan samman nidhi", "प्रधानमंत्री किसान सम्मान निधि", "पीएम किसान"),
    "cm-kisan-kalyan": ("mukhyamantri kisan kalyan", "मुख्यमंत्री किसान कल्याण", "किसान कल्याण"),
    "mpdage-agri-machinery": ("mpdage", "e-krishi yantra", "कृषि यंत्र अनुदान", "ई-कृषि यंत्र"),
    "pm-fasal-bima": ("pmfby", "pradhan mantri fasal bima", "प्रधानमंत्री फसल बीमा"),
    "ladli-behna": ("ladli behna", "लाड़ली बहना", "लाडली बहना"),
    "ladli-laxmi": ("ladli laxmi", "लाड़ली लक्ष्मी", "लाडली लक्ष्मी"),
    "pmay-gramin": ("pmay-g", "pmay gramin", "pradhan mantri awas yojana gramin", "प्रधानमंत्री आवास योजना ग्रामीण"),
    "sambal-2": ("sambal", "संबल योजना", "मुख्यमंत्री जन कल्याण"),
    "jal-jeevan-mission-mp": ("jal jeevan mission", "जल जीवन मिशन"),
    "kanya-vivah-nikah": ("mukhyamantri kanya vivah", "मुख्यमंत्री कन्या विवाह", "कन्या विवाह योजना"),
    "indira-gandhi-old-age-pension": ("indira gandhi national old age pension", "वृद्धावस्था पेंशन", "इंदिरा गांधी राष्ट्रीय वृद्धावस्था पेंशन"),
    "ddu-gky": ("ddu-gky", "deendayal upadhyaya grameen kaushalya", "दीनदयाल उपाध्याय ग्रामीण कौशल्य"),
    "swachh-bharat-mission-gramin": ("swachh bharat mission gramin", "sbm-g", "स्वच्छ भारत मिशन ग्रामीण"),
}


def _feed_entry_matches_scheme(source: dict[str, Any], resource: dict[str, Any]) -> bool:
    """Do not attach an all-government press-release feed to the wrong scheme."""
    scheme_id = str(source.get("scheme_id") or "")
    if scheme_id == "discovery":
        return True
    terms = _FEED_SCHEME_TERMS.get(scheme_id)
    if not terms:
        return True
    haystack = normalise_text(
        f"{resource.get('label', '')} {resource.get('description', '')} "
        f"{resource.get('title', '')} {resource.get('url', '')}"
    ).casefold()
    return any(term.casefold() in haystack for term in terms)


def _resource_matches_scheme(source: dict[str, Any], resource: dict[str, Any], absolute_url: str) -> bool:
    """Filter cross-scheme press releases before spending time fetching them.

    PIB is a central-government-wide feed. A PIB article linked from the
    PM-KISAN feed index is not a PM-KISAN update unless its own title,
    description or URL identifies PM-KISAN.
    """
    host = (urlparse(absolute_url).hostname or "").lower()
    if host in {"pib.gov.in", "www.pib.gov.in"}:
        candidate = dict(resource)
        candidate["url"] = absolute_url
        return _feed_entry_matches_scheme(source, candidate)
    if str(resource.get("resource_type") or "") == "feed_entry":
        return _feed_entry_matches_scheme(source, resource)
    return True


def _keep_queued_candidate(item: dict[str, Any]) -> bool:
    source_url = str(item.get("source_url") or "")
    if item.get("event_candidates") or item.get("date_event_candidates"):
        return True
    if not (
        _NOTICE_LINK.search(source_url)
        or re.search(r"pressrelease|press-release|notice|notification|circular|specificdocs|gazette", urlparse(source_url).path, re.I)
    ):
        return False
    facts = item.get("facts") or {}
    has_evidence = bool(
        facts.get("evidence_snippets")
        or facts.get("date_evidence")
        or facts.get("amount_evidence")
        or item.get("event_candidates")
    )
    if not has_evidence:
        return False
    if item.get("scheme_id") == "pm-kisan":
        evidence = " ".join(str(x) for x in facts.get("evidence_snippets", []))
        evidence += " " + str(item.get("title") or "")
        return _feed_entry_matches_scheme({"scheme_id": "pm-kisan"}, {"label": evidence})
    return True


def _is_notice_candidate(
    source: dict[str, str],
    extracted: dict[str, Any],
    events: list[dict[str, Any]],
) -> bool:
    if events:
        return True
    url = str(source.get("url") or "")
    path = urlparse(url).path.lower()
    title = str(extracted.get("title") or source.get("resource_title") or "")
    resource_type = str(source.get("resource_type") or "")
    host = (urlparse(url).hostname or "").lower()
    # PIB hosts carry releases from every ministry. Never assign an unrelated
    # PIB article to the scheme merely because it was linked from a feed page.
    if host in {"pib.gov.in", "www.pib.gov.in"} and source.get("scheme_id") != "discovery":
        evidence = {
            "title": title,
            "description": str(extracted.get("text") or "")[:6000],
            "url": url,
        }
        if not _feed_entry_matches_scheme({"scheme_id": source.get("scheme_id")}, evidence):
            return False
    if resource_type in {"feed_entry", "official_notice"}:
        return True
    if re.search(r"pressrelease|press-release|notice|notification|circular|government.?order|office.?order|specificdocs|gazette", path, re.I):
        return True
    if re.search(r"press release|notification|notice|circular|government order|office order|अधिसूचना|प्रेस विज्ञप्ति|शासन आदेश|परिपत्र", title, re.I):
        return True
    # A PDF/linked document by itself is not necessarily an announcement:
    # only specific notice-like names are candidate-worthy.
    if resource_type == "linked_pdf" and _NOTICE_LINK.search(f"{title} {path}"):
        return True
    return False


def scan_registry(
    *,
    registry_path: Path = REGISTRY_DEFAULT,
    state_path: Path = STATE_DEFAULT,
    queue_path: Path = QUEUE_DEFAULT,
    session: Any = requests,
) -> dict[str, Any]:
    sources = collect_registry_sources(registry_path)
    state = load_json_object(state_path, {"schema_version": 1, "sources": {}, "last_scan_at": None})
    if state.get("schema_version") != 1 or not isinstance(state.get("sources"), dict):
        raise RuntimeError("Unsupported source monitor state schema")
    state.setdefault("pmkisan_latest_confirmed_instalment", _initial_pmkisan_instalment())
    state.setdefault("pmkisan_seen_events", {})
    queue = load_json_object(queue_path, {"schema_version": 1, "items": []})
    if queue.get("schema_version") != 1 or not isinstance(queue.get("items"), list):
        raise RuntimeError("Unsupported source review queue schema")
    from scheme_event_alerts import load_event_state
    scheme_event_state = load_event_state(SCHEME_EVENT_STATE_PATH)
    detected_scheme_date_events: list[dict[str, Any]] = []

    checked_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    # Drop stale generic homepage/feed-directory alerts created by the earlier
    # crawler. The review queue should contain actual notices or explicit events.
    queue_by_key = {
        item.get("candidate_id"): item
        for item in queue["items"]
        if isinstance(item, dict) and _keep_queued_candidate(item)
    }
    success_count = 0
    error_count = 0
    baseline_count = 0
    changed_count = 0
    source_log: list[dict[str, Any]] = []

    def fetch_one(source: dict[str, str]) -> tuple[dict[str, Any] | None, str | None]:
        try:
            return fetch_source(source["url"], session=session), None
        except Exception as exc:
            return None, str(exc)[:1000]

    # Fetch several portals concurrently, but apply state changes in registry
    # order so cache/queue commits remain deterministic.
    with ThreadPoolExecutor(max_workers=5) as executor:
        fetched = list(executor.map(fetch_one, sources))

    # Discover linked circulars, official notices and RSS entries, not just PDFs.
    # This is deliberately bounded to avoid crawling whole government portals.
    existing_urls = {item["url"] for item in sources}
    discovered_resources: list[dict[str, str]] = []
    for source, (extracted_result, fetch_error) in zip(sources, fetched):
        if fetch_error or not extracted_result:
            continue
        per_parent = 0
        resources = list(extracted_result.get("resources", []))
        resource_index = {
            str(item.get("url") or ""): item
            for item in resources
            if isinstance(item, dict) and item.get("url")
        }
        for entry in extracted_result.get("feed_entries", []):
            if not entry.get("link"):
                continue
            entry_url = str(entry["link"])
            if entry_url in resource_index:
                resource_index[entry_url].update({
                    "label": entry.get("title", ""),
                    "resource_type": "feed_entry",
                    "published_at": entry.get("published_at", ""),
                    "description": entry.get("description", "")[:1000],
                })
            else:
                item = {
                    "label": entry.get("title", ""),
                    "url": entry_url,
                    "resource_type": "feed_entry",
                    "published_at": entry.get("published_at", ""),
                    "description": entry.get("description", "")[:1000],
                }
                resources.append(item)
                resource_index[entry_url] = item
        for resource in resources:
            raw_url = str(resource.get("url") or "").strip()
            if not raw_url:
                continue
            absolute = urljoin(source["url"], raw_url)
            if not is_government_url(absolute) or absolute in existing_urls:
                continue
            label = str(resource.get("label") or "")
            resource_type = str(resource.get("resource_type") or _resource_kind(label, absolute) or "")
            if resource_type not in {"linked_pdf", "feed", "official_notice", "feed_entry"}:
                continue
            if not _resource_matches_scheme(source, resource, absolute):
                continue
            # RSS item links are already individual notices. For all other
            # links, crawl only notice/document endpoints, never every menu link.
            parent_prior = state["sources"].get(source["url"], {})
            parent_fingerprint = hashlib.sha256(extracted_result["text"].encode("utf-8")).hexdigest()
            parent_changed = bool(
                isinstance(parent_prior, dict)
                and parent_prior.get("fingerprint")
                and parent_prior.get("fingerprint") != parent_fingerprint
            )
            discovered = {
                "url": absolute,
                "scheme_id": source["scheme_id"],
                "scheme_name": source["scheme_name"],
                "resource_title": label[:300],
                "resource_type": resource_type,
                "parent_url": source["url"],
                "parent_page_changed": parent_changed,
                "action_url": source.get("action_url", ""),
                "action_label_hi": source.get("action_label_hi", "सरकारी सेवा / जानकारी देखें"),
                "beneficiary_status_url": source.get("beneficiary_status_url", ""),
                "beneficiary_status_label_hi": source.get("beneficiary_status_label_hi", "लाभार्थी स्थिति देखें"),
            }
            if resource.get("published_at"):
                discovered["published_at"] = str(resource["published_at"])[:100]
            if resource.get("description"):
                discovered["feed_description"] = str(resource["description"])[:1000]
            discovered_resources.append(discovered)
            existing_urls.add(absolute)
            per_parent += 1
            if per_parent >= 5 or len(discovered_resources) >= 50:
                break
        if len(discovered_resources) >= 50:
            break

    if discovered_resources:
        with ThreadPoolExecutor(max_workers=5) as executor:
            linked_fetched = list(executor.map(fetch_one, discovered_resources))
        sources.extend(discovered_resources)
        fetched.extend(linked_fetched)

    for source, (extracted_result, fetch_error) in zip(sources, fetched):
        url = source["url"]
        prior = state["sources"].get(url, {})
        try:
            if fetch_error:
                raise SourceFetchError(fetch_error)
            if extracted_result is None:
                raise SourceFetchError("Fetcher returned no content")
            extracted = extracted_result
            success_count += 1
            fingerprint = hashlib.sha256(extracted["text"].encode("utf-8")).hexdigest()
            previous_fingerprint = prior.get("fingerprint") if isinstance(prior, dict) else None
            if not previous_fingerprint:
                is_new_feed_item = (
                    source.get("resource_type") == "feed_entry"
                    and _is_recent_feed_entry(str(source.get("published_at") or ""), checked_at)
                )
                newly_linked_notice = (
                    bool(source.get("parent_page_changed"))
                    and source.get("resource_type") in {"feed_entry", "official_notice"}
                )
                change = "new_resource" if (is_new_feed_item or newly_linked_notice) else "baseline"
            else:
                change = "unchanged" if previous_fingerprint == fingerprint else "changed"
            state["sources"][url] = {
                "scheme_id": source["scheme_id"],
                "fingerprint": fingerprint,
                "title": extracted["title"][:300],
                "kind": extracted["kind"],
                "retrieval_method": extracted["retrieval_method"],
                **({
                    "resource_type": source["resource_type"],
                    "parent_url": source.get("parent_url"),
                    "published_at": source.get("published_at", ""),
                } if source.get("resource_type") else {}),
                "last_checked_at": checked_at,
                "last_change": change,
                "last_error": None,
            }

            events: list[dict[str, Any]] = []
            # Reuse the dedicated instalment parser, but still preserve evidence
            # and review-only status for every extracted government notice.
            source_path = urlparse(url).path.lower()
            is_feed_index = extracted["kind"] == "rss" or bool(re.search(r"rss|viewrss|feed", source_path, re.I))
            if source["scheme_id"] == "pm-kisan" and not is_feed_index:
                try:
                    from pmkisan_instalment_monitor import detect_instalment_events
                    events = detect_instalment_events(
                        extracted["title"] or str(source.get("resource_title") or source["scheme_name"]),
                        extracted["text"],
                        url,
                    )
                    events = record_new_pmkisan_events(events, state, url, checked_at)
                except Exception:
                    events = []

            facts = extract_facts(extracted["text"])
            date_events: list[dict[str, Any]] = []
            if (
                source["scheme_id"] != "discovery"
                and change in {"changed", "new_resource"}
                and extracted.get("retrieval_method") == "direct"
                and extracted.get("kind") != "pdf_ocr"
                and not is_feed_index
            ):
                try:
                    from scheme_event_alerts import detect_scheme_date_events
                    event_title = (
                        extracted["title"]
                        or str(source.get("resource_title") or "")
                        or (extracted["headings"][0] if extracted.get("headings") else "")
                    )
                    date_events = detect_scheme_date_events(
                        source["scheme_id"],
                        source["scheme_name"],
                        event_title,
                        extracted["text"],
                        url,
                        retrieval_method=extracted["retrieval_method"],
                    )
                    detected_scheme_date_events.extend(date_events)
                except Exception as event_error:
                    source_log.append({
                        "url": url,
                        "scheme_id": source["scheme_id"],
                        "status": "date_event_parse_failed",
                        "error": str(event_error)[:300],
                    })
            notice_candidate = _is_notice_candidate(source, extracted, events) or bool(date_events)
            if change == "changed":
                changed_count += 1
            elif change in {"baseline", "new_resource"}:
                baseline_count += 1
            has_relevant_evidence = bool(
                facts.get("evidence_snippets")
                or facts.get("date_evidence")
                or facts.get("amount_evidence")
                or events
                or date_events
            )
            if ((change in {"changed", "new_resource"} and notice_candidate) or events or date_events) and has_relevant_evidence:
                title = (
                    extracted["title"]
                    or str(source.get("resource_title") or "")
                    or (extracted["headings"][0] if extracted["headings"] else source["scheme_name"])
                )
                candidate = {
                    "candidate_id": _candidate_key(url, fingerprint),
                    "scheme_id": source["scheme_id"],
                    "scheme_name_hi": source["scheme_name"],
                    "title": title[:300],
                    "source_url": url,
                    "detected_at": checked_at,
                    "change_type": "new_pmkisan_instalment_event" if events else (
                        "new_scheme_date_event" if date_events else (
                            "new_official_notice" if change == "new_resource" else "government_notice_changed"
                        )
                    ),
                    "retrieval_method": extracted["retrieval_method"],
                    "resource_type": source.get("resource_type", extracted["kind"]),
                    "parent_source_url": source.get("parent_url", ""),
                    "source_published_at": source.get("published_at", ""),
                    "action_url": source.get("action_url", ""),
                    "action_label_hi": source.get("action_label_hi", "सरकारी सेवा / जानकारी देखें"),
                    "beneficiary_status_url": source.get("beneficiary_status_url", ""),
                    "beneficiary_status_label_hi": source.get("beneficiary_status_label_hi", "लाभार्थी स्थिति देखें"),
                    "publication_status": "review_required",
                    "facts": facts,
                    "event_candidates": events,
                    "date_event_candidates": date_events,
                    "draft_telegram_hi": build_hindi_draft(
                        source["scheme_name"], url, facts, events,
                        action_url=source.get("action_url", ""),
                        action_label_hi=source.get("action_label_hi", "सरकारी सेवा / जानकारी देखें"),
                        beneficiary_status_url=source.get("beneficiary_status_url", ""),
                        beneficiary_status_label_hi=source.get("beneficiary_status_label_hi", "लाभार्थी स्थिति देखें"),
                    ),
                    "draft_whatsapp_hi": build_hindi_draft(
                        source["scheme_name"], url, facts, events,
                        action_url=source.get("action_url", ""),
                        action_label_hi=source.get("action_label_hi", "सरकारी सेवा / जानकारी देखें"),
                        beneficiary_status_url=source.get("beneficiary_status_url", ""),
                        beneficiary_status_label_hi=source.get("beneficiary_status_label_hi", "लाभार्थी स्थिति देखें"),
                    ),
                    "evidence_note": "यह आधिकारिक स्रोत/नोटिस स्वचालित रूप से निकाला गया है। तारीख, राशि, पात्रता और लागू होने की स्थिति मूल दस्तावेज़ में जाँचें।",
                }
                queue_by_key[candidate["candidate_id"]] = candidate
            
            source_log.append({
                "url": url,
                "scheme_id": source["scheme_id"],
                "status": change,
                "retrieval_method": extracted["retrieval_method"],
                "kind": extracted["kind"],
                "resource_type": source.get("resource_type", ""),
                "parent_url": source.get("parent_url", ""),
                "fingerprint": fingerprint,
            })
        except Exception as exc:
            error_count += 1
            error = str(exc)[:1000]
            state["sources"][url] = {
                "scheme_id": source["scheme_id"],
                "last_checked_at": checked_at,
                "last_error": error,
                "last_change": "fetch_failed",
                **({"fingerprint": prior["fingerprint"]} if isinstance(prior, dict) and prior.get("fingerprint") else {}),
            }
            source_log.append({
                "url": url, "scheme_id": source["scheme_id"],
                "status": "fetch_failed", "error": error,
            })

    # Refresh action/status links on older queued candidates as the registry improves.
    action_by_scheme: dict[str, dict[str, str]] = {}
    for source in sources:
        scheme_id = str(source.get("scheme_id") or "")
        metadata = {
            key: str(source.get(key) or "")
            for key in (
                "action_url", "action_label_hi",
                "beneficiary_status_url", "beneficiary_status_label_hi",
            )
            if source.get(key)
        }
        if metadata and scheme_id:
            action_by_scheme.setdefault(scheme_id, metadata)
    for candidate in queue_by_key.values():
        metadata = action_by_scheme.get(str(candidate.get("scheme_id") or ""), {})
        for key, value in metadata.items():
            candidate[key] = value
        status_url = metadata.get("beneficiary_status_url") or metadata.get("action_url", "")
        status_label = metadata.get("beneficiary_status_label_hi") or metadata.get("action_label_hi", "सरकारी सेवा देखें")
        if status_url and candidate.get("event_candidates"):
            for field in ("draft_telegram_hi", "draft_whatsapp_hi"):
                text_value = str(candidate.get(field) or "")
                if status_url not in text_value:
                    candidate[field] = f"{text_value}\n{status_label}: {status_url}".strip()

    # Keep only the latest candidate per original notice URL. Different
    # RSS feeds/proxies can return the same PIB article more than once.
    latest_by_source: dict[tuple[str, str], dict[str, Any]] = {}
    for item in sorted(
        queue_by_key.values(),
        key=lambda row: row.get("detected_at", ""),
        reverse=True,
    ):
        source_key = (str(item.get("scheme_id") or ""), str(item.get("source_url") or ""))
        latest_by_source.setdefault(source_key, item)
    queue["items"] = list(latest_by_source.values())[:MAX_QUEUE_ITEMS]
    queue["updated_at"] = checked_at
    from scheme_event_alerts import queue_detected_events, save_event_state
    new_scheme_date_alerts = queue_detected_events(
        scheme_event_state, detected_scheme_date_events, checked_at
    )
    save_event_state(scheme_event_state, SCHEME_EVENT_STATE_PATH)
    state["last_scan_at"] = checked_at
    state["last_scan_summary"] = {
        "sources_total": len(sources),
        "sources_ok": success_count,
        "sources_failed": error_count,
        "new_baselines": baseline_count,
        "changed_sources": changed_count,
        "review_candidates": len(queue["items"]),
        "scheme_date_events_queued": new_scheme_date_alerts,
        "pdf_ocr_sources": sum(1 for item in source_log if item.get("kind") == "pdf_ocr"),
    }
    state["last_source_log"] = source_log
    atomic_write_json(state_path, state)
    atomic_write_json(queue_path, queue)

    summary = dict(state["last_scan_summary"])
    print("MP Yojana source scan:", json.dumps(summary, ensure_ascii=False))
    for item in source_log:
        suffix = f" ({item.get('retrieval_method', '')})" if item.get("retrieval_method") else ""
        print(f"{item['status']}: {item['scheme_id']} {item['url']}{suffix}")
        if item.get("error"):
            print(f"  ERROR: {item['error'][:300]}")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract and monitor registered official scheme sources")
    parser.add_argument("command", choices=("scan",))
    parser.add_argument("--registry", type=Path, default=REGISTRY_DEFAULT)
    parser.add_argument("--state", type=Path, default=STATE_DEFAULT)
    parser.add_argument("--queue", type=Path, default=QUEUE_DEFAULT)
    args = parser.parse_args()
    try:
        summary = scan_registry(
            registry_path=args.registry,
            state_path=args.state,
            queue_path=args.queue,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0 if summary["sources_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
