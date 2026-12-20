import json

from change_tracker import (
    already_published,
    observe_scheme,
    record_publication,
    revision_hash,
)


def sample(**changes):
    value = {
        "name": "किसान सहायता योजना",
        "department": "कृषि विभाग",
        "purpose": "किसानों को सहायता",
        "eligibility": "पात्र किसान",
        "benefit": "आर्थिक सहायता",
        "documents": "आधार और बैंक विवरण",
        "opening_date": "2026-12-01",
        "closing_date": "2027-01-15",
        "application_url": "https://example.gov.in/apply",
        "official_source_url": "https://example.gov.in/notice",
        "source_checked_on": "2026-12-20",
    }
    value.update(changes)
    return value


def test_first_observation_is_new_then_same_facts_are_unchanged(tmp_path):
    cache = tmp_path / "cache.json"
    first = observe_scheme("pm-kisan", sample(), cache_path=cache, checked_at="day-1")
    second = observe_scheme(
        "pm-kisan", sample(source_checked_on="2026-12-21"),
        cache_path=cache, checked_at="day-2",
    )
    assert first["change"] == "new"
    assert second["change"] == "unchanged"
    assert second["changed_fields"] == []


def test_meaningful_fact_change_is_detected_and_named(tmp_path):
    cache = tmp_path / "cache.json"
    observe_scheme("mpdage-round-1", sample(), cache_path=cache)
    result = observe_scheme(
        "mpdage-round-1", sample(closing_date="2027-01-31"), cache_path=cache
    )
    assert result["change"] == "changed"
    assert result["changed_fields"] == ["closing_date"]


def test_revision_hash_ignores_scan_metadata_but_includes_source_and_deadline():
    assert revision_hash(sample()) == revision_hash(sample(source_checked_on="2026-12-22"))
    assert revision_hash(sample()) != revision_hash(sample(closing_date="2027-02-01"))
    assert revision_hash(sample()) != revision_hash(sample(official_source_url="https://example.gov.in/new-notice"))


def test_publication_ledger_blocks_same_revision_but_allows_new_revision(tmp_path):
    ledger = tmp_path / "published.json"
    revision = revision_hash(sample())
    assert not already_published("pm-kisan", revision, publications_path=ledger)
    assert record_publication("pm-kisan", revision, "101", publications_path=ledger)
    assert already_published("pm-kisan", revision, publications_path=ledger)
    assert not record_publication("pm-kisan", revision, "102", publications_path=ledger)
    next_revision = revision_hash(sample(closing_date="2027-02-01"))
    assert not already_published("pm-kisan", next_revision, publications_path=ledger)


def test_state_is_valid_json_and_persists(tmp_path):
    cache = tmp_path / "cache.json"
    observe_scheme("scheme-1", sample(), cache_path=cache)
    saved = json.loads(cache.read_text(encoding="utf-8"))
    assert saved["scheme-1"]["revision"] == revision_hash(sample())


def test_revision_hash_includes_application_route_and_instructions():
    assert revision_hash(sample()) != revision_hash(
        sample(application_url="https://example.gov.in/new-apply")
    )
    assert revision_hash(sample()) != revision_hash(
        sample(application_process="ग्राम पंचायत में आवेदन जमा करें।")
    )
    assert revision_hash(sample()) != revision_hash(
        sample(application_link_label="सीधे आवेदन करें")
    )
