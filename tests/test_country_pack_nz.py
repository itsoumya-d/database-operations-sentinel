import json
from pathlib import Path

import pytest

from sentinel.config import FailoverPolicy
from sentinel.country_pack import (
    CountryPackError,
    evaluate_country_compliance,
    list_countries,
    load_country_pack,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_default_pack_matches_failover_policy_defaults():
    assert FailoverPolicy.from_country("default") == FailoverPolicy()
    assert set(list_countries()) >= {"default", "nz"}


def test_unknown_country_raises_clear_error():
    with pytest.raises(CountryPackError, match="Unknown country pack"):
        load_country_pack("xx")
    with pytest.raises(CountryPackError, match="Country code must be non-empty"):
        load_country_pack("")


def test_nz_ipp5_storage_security_and_72h_breach_window():
    """Official worked check from https://www.privacy.org.nz/privacy-principles/5/."""
    passing = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": True,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 72,
            "personal_data_retention_expired": False,
            "cross_border_disclosure": False,
            "tax_records_retention_years": 7,
            "tax_record_language": "en",
            "tax_storage_location": "nz",
        },
    )
    assert passing.passed is True
    assert passing.controls_passed == passing.controls_total == 4

    failing = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": False,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 96,
            "personal_data_retention_expired": False,
            "cross_border_disclosure": False,
            "tax_records_retention_years": 7,
            "tax_record_language": "en",
            "tax_storage_location": "nz",
        },
    )
    assert failing.passed is False
    ipp5 = next(r for r in failing.clause_results if r.rule_id == "nz-ipp5-storage-security-and-breach-notify")
    assert ipp5.passed is False
    assert ipp5.source_url == "https://www.privacy.org.nz/privacy-principles/5/"


def test_nz_ipp9_retention_expiry():
    """Official worked check from https://www.privacy.org.nz/privacy-principles/9/."""
    report = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": True,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 24,
            "personal_data_retention_expired": True,
            "cross_border_disclosure": False,
            "tax_records_retention_years": 7,
            "tax_record_language": "mi",
            "tax_storage_location": "nz",
        },
    )
    assert report.passed is False
    ipp9 = next(r for r in report.clause_results if r.rule_id == "nz-ipp9-retention-limit")
    assert ipp9.passed is False
    assert ipp9.source_url == "https://www.privacy.org.nz/privacy-principles/9/"


def test_nz_ipp12_cross_border_safeguards():
    """Official worked check from https://www.privacy.org.nz/privacy-principles/12/."""
    blocked = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": True,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 48,
            "personal_data_retention_expired": False,
            "cross_border_disclosure": True,
            "cross_border_basis": "none",
            "tax_records_retention_years": 7,
            "tax_record_language": "en",
            "tax_storage_location": "nz",
        },
    )
    assert blocked.passed is False
    ipp12 = next(r for r in blocked.clause_results if r.rule_id == "nz-ipp12-cross-border-disclosure")
    assert ipp12.passed is False
    assert ipp12.source_url == "https://www.privacy.org.nz/privacy-principles/12/"

    allowed = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": True,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 48,
            "personal_data_retention_expired": False,
            "cross_border_disclosure": True,
            "cross_border_basis": "comparable_safeguards",
            "tax_records_retention_years": 7,
            "tax_record_language": "en",
            "tax_storage_location": "nz",
        },
    )
    assert allowed.passed is True


def test_nz_ird_seven_year_record_keeping():
    """Official worked check from https://www.ird.govt.nz/managing-my-tax/record-keeping."""
    too_short = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": True,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 48,
            "personal_data_retention_expired": False,
            "cross_border_disclosure": False,
            "tax_records_retention_years": 5,
            "tax_record_language": "en",
            "tax_storage_location": "offshore",
            "offshore_ird_approved": False,
        },
    )
    assert too_short.passed is False
    ird = next(r for r in too_short.clause_results if r.rule_id == "nz-ird-tax-record-keeping")
    assert ird.passed is False
    assert ird.source_url == "https://www.ird.govt.nz/managing-my-tax/record-keeping"

    approved_offshore = evaluate_country_compliance(
        "nz",
        {
            "encryption_at_rest": True,
            "tls_in_transit": True,
            "audit_logging": True,
            "breach_notify_sla_hours": 48,
            "personal_data_retention_expired": False,
            "cross_border_disclosure": False,
            "tax_records_retention_years": 7,
            "tax_record_language": "en",
            "tax_storage_location": "offshore",
            "offshore_ird_approved": True,
        },
    )
    assert approved_offshore.passed is True


def test_sources_lock_and_packs_schema():
    nz_pack = json.loads((REPO_ROOT / "packs" / "nz" / "rules.json").read_text(encoding="utf-8"))
    lock = json.loads((REPO_ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    lock_urls = {s["source_url"] for s in lock["sources"]}
    for rule in nz_pack["rules"]:
        assert {"id", "what_it_decides", "values", "source_url", "checked_on"} <= set(rule.keys())
        assert rule["source_url"] in lock_urls
