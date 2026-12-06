"""Tests for the Germany (de) statutory and operational country pack."""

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

REPO_ROOT = Path(__file__).resolve().parents[1]

OFFICIAL_GDPR_URL = "https://eur-lex.europa.eu/legal-content/EN/TXT/HTML/?uri=CELEX:32016R0679"
OFFICIAL_BDSG_38_URL = "https://www.gesetze-im-internet.de/bdsg_2018/__38.html"
OFFICIAL_AO_147_URL = "https://www.gesetze-im-internet.de/ao_1977/__147.html"


def _compliant_de_state() -> dict:
    return {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 24,
        "retention_days": 180,
        "max_retention_days": 365,
        "restricted_transfer": True,
        "transfer_mechanism": "standard_contractual_clauses",
        "automated_processing_staff": 25,
        "dpia_required": True,
        "commercial_data_transfer": False,
        "dpo_appointed": True,
        "books_retention_years": 10,
        "booking_vouchers_retention_years": 8,
        "business_letters_retention_years": 6,
        "tax_storage_location": "de",
        "finanzbehoerde_approved": False,
    }


def test_de_pack_is_explicit_and_listed() -> None:
    countries = list_countries()
    assert "de" in countries
    assert "nz" in countries
    assert "gb" in countries
    with pytest.raises(CountryPackError, match="Unknown country pack 'zz'"):
        load_country_pack("zz")


def test_de_policy_from_country_loads_defaults() -> None:
    policy = FailoverPolicy.from_country("de")
    assert policy.max_replication_lag_seconds == 2.0
    assert policy.max_connection_utilization_pct == 80.0
    assert policy.require_strict_quorum is True


def test_de_compliant_cluster_passes_all_six_statutory_rules() -> None:
    """Worked compliant German PostgreSQL cluster citing GDPR (EUR-Lex), BDSG § 38, and AO § 147."""
    report = evaluate_country_compliance("de", _compliant_de_state())
    assert report.passed is True
    assert report.controls_passed == 6
    assert report.controls_total == 6
    urls = {r.rule_id: r.source_url for r in report.clause_results}
    assert urls["de-gdpr-art32-security-controls"] == OFFICIAL_GDPR_URL
    assert urls["de-gdpr-art33-breach-72h"] == OFFICIAL_GDPR_URL
    assert urls["de-bdsg-38-dpo-threshold"] == OFFICIAL_BDSG_38_URL
    assert urls["de-ao-147-tax-record-keeping"] == OFFICIAL_AO_147_URL

    lock = json.loads((REPO_ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    de_entries = [entry for entry in lock["sources"] if entry.get("country") == "de"]
    assert len(de_entries) == 6
    locked_urls = {entry["id"]: entry["source_url"] for entry in de_entries}
    assert locked_urls == urls
    assert all(entry["checked_on"] == "2026-12-06" for entry in de_entries)


def test_de_bdsg_38_requires_dpo_at_20_staff_or_dpia() -> None:
    """BDSG § 38(1) (https://www.gesetze-im-internet.de/bdsg_2018/__38.html): 20+ staff OR Art. 35 DPIA."""
    # Case A: 20 automated-processing staff without DPO fails
    over_headcount = _compliant_de_state()
    over_headcount.update({"automated_processing_staff": 20, "dpia_required": False, "dpo_appointed": False})
    r1 = evaluate_country_compliance("de", over_headcount)
    assert r1.passed is False
    dpo_1 = next(c for c in r1.clause_results if c.rule_id == "de-bdsg-38-dpo-threshold")
    assert dpo_1.passed is False
    assert dpo_1.source_url == OFFICIAL_BDSG_38_URL

    # Case B: <20 staff still requires DPO when Art. 35 DPIA applies
    dpia_state = _compliant_de_state()
    dpia_state.update({"automated_processing_staff": 5, "dpia_required": True, "dpo_appointed": False})
    r2 = evaluate_country_compliance("de", dpia_state)
    assert r2.passed is False
    dpo_2 = next(c for c in r2.clause_results if c.rule_id == "de-bdsg-38-dpo-threshold")
    assert dpo_2.passed is False


def test_de_ao_147_and_146_enforce_retention_and_non_eu_approval() -> None:
    """AO § 147(3) (https://www.gesetze-im-internet.de/ao_1977/__147.html): 10y books, 8y vouchers, 6y letters."""
    # 7-year booking vouchers fails the 8-year BEG IV requirement
    short_voucher = _compliant_de_state()
    short_voucher["booking_vouchers_retention_years"] = 7
    r1 = evaluate_country_compliance("de", short_voucher)
    assert r1.passed is False
    ao_1 = next(c for c in r1.clause_results if c.rule_id == "de-ao-147-tax-record-keeping")
    assert ao_1.passed is False
    assert ao_1.source_url == OFFICIAL_AO_147_URL

    # Storage outside EU without Finanzbehoerde approval fails, while approved third-country storage passes
    us_unapproved = _compliant_de_state()
    us_unapproved.update({"tax_storage_location": "us", "finanzbehoerde_approved": False})
    r2 = evaluate_country_compliance("de", us_unapproved)
    assert r2.passed is False

    us_approved = _compliant_de_state()
    us_approved.update({"tax_storage_location": "us", "finanzbehoerde_approved": True})
    r3 = evaluate_country_compliance("de", us_approved)
    assert r3.passed is True


def test_de_gdpr_breach_72h_and_third_country_transfer_failures() -> None:
    """GDPR Art. 33(1) 72h notification & Art. 45-46 safeguards (EUR-Lex CELEX:32016R0679)."""
    broken = _compliant_de_state()
    broken.update(
        {
            "breach_notify_sla_hours": 96,
            "restricted_transfer": True,
            "transfer_mechanism": "none",
        }
    )
    report = evaluate_country_compliance("de", broken)
    assert report.passed is False
    assert report.controls_passed == 4
    failed = {r.rule_id: r for r in report.clause_results if not r.passed}
    assert set(failed) == {"de-gdpr-art33-breach-72h", "de-gdpr-ch5-third-country-transfers"}
    assert all(r.source_url == OFFICIAL_GDPR_URL for r in failed.values())
