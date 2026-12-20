"""Persistent JSON change detection and publication deduplication.

Only factual fields participate in the revision hash. Scan timestamps and
source-check dates do not create a new public post by themselves.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

DEFAULT_CACHE = Path("data/scheme_cache.json")
DEFAULT_PUBLICATIONS = Path("data/publication_log.json")

FACT_FIELDS = (
    "name",
    "department",
    "purpose",
    "eligibility",
    "benefit",
    "documents",
    "application_link_label",
    "application_process",
    "opening_date",
    "closing_date",
    "application_url",
    "official_source_url",
)


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"Cannot safely read state file {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"State file {path} must contain a JSON object")
    return value


def _write(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temp.replace(path)


def revision_hash(scheme: dict[str, Any]) -> str:
    facts = {key: str(scheme.get(key) or "").strip() for key in FACT_FIELDS}
    canonical = json.dumps(facts, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def observe_scheme(
    scheme_id: str,
    scheme: dict[str, Any],
    *,
    cache_path: Path = DEFAULT_CACHE,
    checked_at: str = "",
) -> dict[str, Any]:
    """Save latest facts and return new/changed/unchanged plus changed fields."""
    cache = _read(cache_path)
    current_hash = revision_hash(scheme)
    previous = cache.get(str(scheme_id))
    previous_hash = previous.get("revision") if isinstance(previous, dict) else None

    if previous_hash is None:
        change = "new"
    elif previous_hash == current_hash:
        change = "unchanged"
    else:
        old_facts = previous.get("facts", {})
        new_facts = {key: str(scheme.get(key) or "").strip() for key in FACT_FIELDS}
        change = "changed"
        changed_fields = [key for key in FACT_FIELDS if old_facts.get(key, "") != new_facts[key]]
        cache[str(scheme_id)] = {
            "revision": current_hash,
            "facts": new_facts,
            "last_checked_at": checked_at,
        }
        _write(cache_path, cache)
        return {"change": change, "revision": current_hash, "changed_fields": changed_fields}

    facts = {key: str(scheme.get(key) or "").strip() for key in FACT_FIELDS}
    cache[str(scheme_id)] = {
        "revision": current_hash,
        "facts": facts,
        "last_checked_at": checked_at,
    }
    _write(cache_path, cache)
    return {"change": change, "revision": current_hash, "changed_fields": []}


def already_published(
    scheme_id: str,
    revision: str,
    platform: str = "telegram",
    *,
    publications_path: Path = DEFAULT_PUBLICATIONS,
) -> bool:
    ledger = _read(publications_path)
    return f"{scheme_id}:{platform}:{revision}" in ledger


def record_publication(
    scheme_id: str,
    revision: str,
    message_id: str,
    platform: str = "telegram",
    *,
    publications_path: Path = DEFAULT_PUBLICATIONS,
    published_at: str = "",
) -> bool:
    """Record a successful publish; return False if this exact revision exists."""
    ledger = _read(publications_path)
    key = f"{scheme_id}:{platform}:{revision}"
    if key in ledger:
        return False
    ledger[key] = {
        "scheme_id": str(scheme_id),
        "platform": platform,
        "revision": revision,
        "message_id": str(message_id),
        "published_at": published_at,
    }
    _write(publications_path, ledger)
    return True
