import json
from pathlib import Path
from urllib.parse import urlparse


REGISTRY = Path(__file__).resolve().parents[1] / "data" / "official_sources.json"


def test_registry_has_unique_scheme_ids_and_official_links():
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    schemes = data["schemes"]
    ids = [scheme["id"] for scheme in schemes]
    assert len(ids) == len(set(ids))
    assert len(schemes) >= 13

    for scheme in schemes:
        assert scheme["name_hi"]
        assert scheme["department_hi"]
        assert scheme["source_checked_on"]
        assert scheme["current_window"]
        assert scheme["current_window_note_hi"]
        assert scheme["sources"]
        for key in ("scheme_info_url", "application_or_service_url", *["sources"]):
            urls = scheme[key] if key == "sources" else [scheme[key]]
            for url in urls:
                parsed = urlparse(url)
                host = (parsed.hostname or "").lower()
                assert parsed.scheme == "https"
                assert host.endswith(".gov.in") or host.endswith(".nic.in") or host.endswith(".mpdage.org")


def test_registry_separates_scheme_information_from_action_destination():
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    for scheme in data["schemes"]:
        assert scheme["scheme_info_url"]
        assert scheme["application_or_service_url"]
        assert scheme["action_label_hi"]
        assert scheme["application_mode"]


def test_registry_does_not_claim_open_windows_without_verified_notice():
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    for scheme in data["schemes"]:
        if scheme["auto_publish"] == "never_without_current_notice":
            assert scheme["current_window"] in {
                "not_verified", "round_specific", "season_specific"
            }
