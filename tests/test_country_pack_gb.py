"""Worked tests for the United Kingdom (GB) country pack from official ICO and GOV.UK pages."""

from __future__ import annotations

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


def _valid_gb_state() -> dict:
    return {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 72,
        "personal_data_retention_expired": False,
        "restricted_transfer": False,
        "accounting_records_retention_years": 6,
        "accounting_records_offsite": False,
    }


def test_gb_pack_listed_and_explicit_selection() -> None:
    assert set(list_countries()) >= {"default", "gb", "nz"}
    assert FailoverPolicy.from_country("gb") == FailoverPolicy()
    with pytest.raises(CountryPackError, match="Unknown country pack"):
        load_country_pack("zz")


def test_gb_ukgdpr_security_and_72h_breach() -> None:
    """Official ICO pages: a-guide-to-data-security and personal-data-breach."""
    ok = evaluate_country_compliance("gb", _valid_gb_state())
    assert ok.passed is True
    assert ok.controls_passed == ok.controls_total == 5

    bad_state = {**_valid_gb_state(), "encryption_at_rest": False, "breach_notify_sla_hours": 73}
    fail = evaluate_country_compliance("gb", bad_state)
    assert fail.passed is False
    sec = next(r for r in fail.clause_results if r.rule_id == "gb-ukgdpr-security-controls")
    breach = next(r for r in fail.clause_results if r.rule_id == "gb-ukgdpr-breach-72h")
    assert sec.passed is False
    assert sec.source_url == "https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/security/a-guide-to-data-security/"
    assert breach.passed is False
    assert breach.source_url == "https://ico.org.uk/for-organisations/report-a-breach/personal-data-breach/"


def test_gb_ukgdpr_storage_limitation() -> None:
    """Official ICO page: storage-limitation."""
    fail = evaluate_country_compliance("gb", {**_valid_gb_state(), "personal_data_retention_expired": True})
    assert fail.passed is False
    storage = next(r for r in fail.clause_results if r.rule_id == "gb-ukgdpr-storage-limitation")
    assert storage.passed is False
    assert storage.source_url == "https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/data-protection-principles/a-guide-to-the-data-protection-principles/storage-limitation/"


def test_gb_ukgdpr_restricted_transfers() -> None:
    """Official ICO page: a-brief-guide-to-international-transfers."""
    blocked = evaluate_country_compliance("gb", {**_valid_gb_state(), "restricted_transfer": True, "transfer_mechanism": "none"})
    assert blocked.passed is False
    tr_bad = next(r for r in blocked.clause_results if r.rule_id == "gb-ukgdpr-restricted-transfers")
    assert tr_bad.passed is False
    assert tr_bad.source_url == "https://ico.org.uk/for-organisations/uk-gdpr-guidance-and-resources/international-transfers/a-brief-guide-to-international-transfers/"

    allowed = evaluate_country_compliance("gb", {**_valid_gb_state(), "restricted_transfer": True, "transfer_mechanism": "uk_adequacy_regulations"})
    assert allowed.passed is True


def test_gb_hmrc_accounting_records_6yr_and_lock() -> None:
    """Official GOV.UK page: company-and-accounting-records."""
    short = evaluate_country_compliance("gb", {**_valid_gb_state(), "accounting_records_retention_years": 5})
    assert short.passed is False
    rec = next(r for r in short.clause_results if r.rule_id == "gb-hmrc-company-accounting-records")
    assert rec.passed is False
    assert rec.source_url == "https://www.gov.uk/running-a-limited-company/company-and-accounting-records"

    offsite_unnotified = evaluate_country_compliance("gb", {**_valid_gb_state(), "accounting_records_offsite": True, "companies_house_notified": False})
    assert offsite_unnotified.passed is False

    lock_data = json.loads((REPO_ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    gb_urls = {s["source_url"] for s in lock_data["sources"] if s.get("country") == "gb"}
    assert rec.source_url in gb_urls
