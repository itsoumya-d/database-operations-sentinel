"""Tests for Netherlands (nl) AVG/GDPR, AP, and tax record-keeping country pack."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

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
OFFICIAL_AP_BREACH_URL = (
    "https://www.autoriteitpersoonsgegevens.nl/en/themes/security/data-breaches/"
    "data-breach-this-is-what-you-have-to-do"
)
OFFICIAL_AP_GDPR_URL = (
    "https://www.autoriteitpersoonsgegevens.nl/en/themes/basic-gdpr/gdpr-basics/the-gdpr-in-brief"
)
OFFICIAL_AP_DPIA_URL = (
    "https://www.autoriteitpersoonsgegevens.nl/en/themes/basic-gdpr/gdpr-in-practice/"
    "data-protection-impact-assessment-dpia"
)
OFFICIAL_RVO_RECORDS_URL = "https://business.gov.nl/regulations/keeping-business-records/"


def _compliant_nl_state() -> Dict[str, Any]:
    return {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 48,
        "breach_occurred": False,
        "breach_register_logged": True,
        "personal_data_retention_expired": False,
        "restricted_transfer": True,
        "transfer_mechanism": "standard_contractual_clauses",
        "high_risk_processing": True,
        "dpia_completed": True,
        "dpia_residual_high_risk": False,
        "ap_prior_consultation_done": False,
        "tax_records_retention_years": 7,
        "immovable_property_records": False,
        "eu_oss_union_scheme": False,
        "digital_files_and_programs_accessible": True,
    }


def test_nl_pack_metadata_and_operational_policy() -> None:
    """Explicitly load NL pack and verify sources.lock.json parity; reject unknown codes."""
    assert "nl" in list_countries()
    pack = load_country_pack("nl")
    assert pack["country"] == "nl"
    assert pack["country_name"] == "Netherlands"
    assert pack["checked_on"] == "2026-12-12"

    expected_urls = {
        "nl-avg-art32-security-controls": OFFICIAL_GDPR_URL,
        "nl-avg-art33-breach-72h-register": OFFICIAL_AP_BREACH_URL,
        "nl-avg-art5-storage-limitation": OFFICIAL_AP_GDPR_URL,
        "nl-avg-ch5-third-country-transfers": OFFICIAL_GDPR_URL,
        "nl-avg-art35-dpia-precheck": OFFICIAL_AP_DPIA_URL,
        "nl-awr-tax-record-keeping": OFFICIAL_RVO_RECORDS_URL,
    }
    rules_by_id = {rule["id"]: rule for rule in pack["rules"]}
    assert set(rules_by_id) == set(expected_urls)
    for rid, rule in rules_by_id.items():
        assert rule["source_url"] == expected_urls[rid]
        assert rule["checked_on"] == "2026-12-12"
        assert rule["what_it_decides"]

    lock = json.loads((REPO_ROOT / "sources.lock.json").read_text(encoding="utf-8"))
    nl_entries = [entry for entry in lock["sources"] if entry.get("country") == "nl"]
    assert {entry["id"]: entry["source_url"] for entry in nl_entries} == expected_urls
    assert all(entry["checked_on"] == "2026-12-12" for entry in nl_entries)

    policy = FailoverPolicy.from_country("nl", timezone="Europe/Amsterdam")
    assert policy.country == "nl"
    assert policy.max_replication_lag_seconds == 2.0
    assert policy.max_connection_utilization_pct == 80.0
    assert policy.require_strict_quorum is True

    with pytest.raises(CountryPackError, match="Unknown country pack 'zz'"):
        evaluate_country_compliance("zz", _compliant_nl_state())


NL_EVAL_CASES = [
    pytest.param({}, True, None, id="01-baseline-compliant-nl"),
    pytest.param(
        {"encryption_at_rest": False, "audit_logging": False},
        False,
        "nl-avg-art32-security-controls",
        id="02-fail-avg-art32-missing-encryption-audit",
    ),
    pytest.param(
        {"breach_notify_sla_hours": 96},
        False,
        "nl-avg-art33-breach-72h-register",
        id="03-fail-ap-breach-sla-exceeds-72h",
    ),
    pytest.param(
        {"breach_occurred": True, "breach_register_logged": False},
        False,
        "nl-avg-art33-breach-72h-register",
        id="04-fail-ap-breach-missing-internal-register-entry",
    ),
    pytest.param(
        {"personal_data_retention_expired": True},
        False,
        "nl-avg-art5-storage-limitation",
        id="05-fail-ap-storage-limitation-expired-data",
    ),
    pytest.param(
        {"restricted_transfer": True, "transfer_mechanism": "none"},
        False,
        "nl-avg-ch5-third-country-transfers",
        id="06-fail-avg-ch5-unapproved-third-country-transfer",
    ),
    pytest.param(
        {"high_risk_processing": True, "dpia_completed": False},
        False,
        "nl-avg-art35-dpia-precheck",
        id="07-fail-ap-dpia-required-before-high-risk-processing",
    ),
    pytest.param(
        {
            "high_risk_processing": True,
            "dpia_completed": True,
            "dpia_residual_high_risk": True,
            "ap_prior_consultation_done": False,
        },
        False,
        "nl-avg-art35-dpia-precheck",
        id="08-fail-ap-dpia-residual-high-risk-without-prior-consultation",
    ),
    pytest.param(
        {"tax_records_retention_years": 6},
        False,
        "nl-awr-tax-record-keeping",
        id="09-fail-rvo-tax-records-under-7-years",
    ),
    pytest.param(
        {"immovable_property_records": True, "tax_records_retention_years": 7},
        False,
        "nl-awr-tax-record-keeping",
        id="10-fail-rvo-immovable-property-under-10-years",
    ),
    pytest.param(
        {"eu_oss_union_scheme": True, "tax_records_retention_years": 9},
        False,
        "nl-awr-tax-record-keeping",
        id="11-fail-rvo-eu-oss-union-scheme-under-10-years",
    ),
    pytest.param(
        {"digital_files_and_programs_accessible": False},
        False,
        "nl-awr-tax-record-keeping",
        id="12-fail-rvo-printed-only-digital-files-inaccessible",
    ),
]


@pytest.mark.parametrize("overrides,expected_passed,failing_rule_id", NL_EVAL_CASES)
def test_nl_statutory_eval_cases(
    overrides: Dict[str, Any],
    expected_passed: bool,
    failing_rule_id: Optional[str],
) -> None:
    """Verify all 12 worked NL compliance cases idempotently with full clause accounting."""
    state = _compliant_nl_state()
    state.update(overrides)
    r1 = evaluate_country_compliance("nl", state, timezone="Europe/Amsterdam")
    r2 = evaluate_country_compliance("nl", state, timezone="Europe/Amsterdam")
    assert r1 == r2
    assert r1.passed is expected_passed
    assert r1.controls_total == 6
    assert r1.controls_passed + sum(1 for c in r1.clause_results if not c.passed) == 6
    if failing_rule_id is not None:
        clause = next(c for c in r1.clause_results if c.rule_id == failing_rule_id)
        assert clause.passed is False
        assert clause.source_url.startswith(("https://www.autoriteitpersoonsgegevens.nl/", "https://business.gov.nl/", "https://eur-lex.europa.eu/"))
