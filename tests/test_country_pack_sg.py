"""Tests for Singapore (sg) PDPA and IRAS country-pack rules and evaluators."""

from __future__ import annotations

from typing import Any, Dict

import pytest

from sentinel.config import FailoverPolicy
from sentinel.country_pack import (
    CountryPackError,
    evaluate_country_compliance,
    list_countries,
    load_country_pack,
)


def _compliant_sg_state() -> Dict[str, Any]:
    return {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 48,
        "breach_affected_individuals": 0,
        "breach_significant_harm": False,
        "pdpc_notified": False,
        "personal_data_retention_expired": False,
        "cross_border_disclosure": True,
        "transfer_mechanism": "comparable_protection_contract",
        "tax_records_retention_years": 5,
        "accounting_software_migrated": True,
        "prior_records_retrievable": True,
    }


def test_sg_pack_metadata_and_operational_policy() -> None:
    assert "sg" in list_countries()
    pack = load_country_pack("sg")
    assert pack["country"] == "sg"
    assert pack["country_name"] == "Singapore"
    assert pack["checked_on"] == "2026-12-08"

    rules_by_id = {rule["id"]: rule for rule in pack["rules"]}
    assert set(rules_by_id) == {
        "sg-pdpa-protection-obligation",
        "sg-pdpa-breach-notification",
        "sg-pdpa-retention-limitation",
        "sg-pdpa-transfer-limitation",
        "sg-iras-tax-record-keeping",
    }
    for rule in pack["rules"]:
        assert rule["checked_on"] == "2026-12-08"
        assert rule["source_url"].startswith(("https://www.pdpc.gov.sg/", "https://www.iras.gov.sg/"))
        assert rule["legal_basis"]
        assert rule["what_it_decides"]

    policy = FailoverPolicy.from_country("sg", timezone="Asia/Singapore")
    assert policy.country == "sg"
    assert policy.max_replication_lag_seconds == 5.0
    assert policy.max_connection_utilization_pct == 85.0


def test_unknown_country_pack_refused() -> None:
    with pytest.raises(CountryPackError, match="Unknown country pack"):
        evaluate_country_compliance("xx", _compliant_sg_state())


SG_EVAL_CASES = [
    pytest.param({}, True, None, id="01-baseline-compliant-sg"),
    pytest.param(
        {"encryption_at_rest": False, "audit_logging": False},
        False,
        "sg-pdpa-protection-obligation",
        id="02-fail-protection-missing-encryption-audit",
    ),
    pytest.param(
        {"tls_in_transit": False},
        False,
        "sg-pdpa-protection-obligation",
        id="03-fail-protection-missing-tls",
    ),
    pytest.param(
        {"breach_notify_sla_hours": 96},
        False,
        "sg-pdpa-breach-notification",
        id="04-fail-breach-sla-exceeds-3-days",
    ),
    pytest.param(
        {"breach_affected_individuals": 700, "pdpc_notified": False},
        False,
        "sg-pdpa-breach-notification",
        id="05-fail-breach-700-individuals-unnotified",
    ),
    pytest.param(
        {"breach_affected_individuals": 10, "breach_significant_harm": True, "pdpc_notified": False},
        False,
        "sg-pdpa-breach-notification",
        id="06-fail-breach-significant-harm-unnotified",
    ),
    pytest.param(
        {"breach_affected_individuals": 499, "breach_significant_harm": False, "pdpc_notified": False},
        True,
        None,
        id="07-pass-breach-499-non-harm-below-scale-threshold",
    ),
    pytest.param(
        {"breach_affected_individuals": 700, "pdpc_notified": True, "breach_notify_sla_hours": 36},
        True,
        None,
        id="08-pass-breach-700-individuals-notified-within-3-days",
    ),
    pytest.param(
        {"personal_data_retention_expired": True},
        False,
        "sg-pdpa-retention-limitation",
        id="09-fail-pdpa-retention-expired",
    ),
    pytest.param(
        {"cross_border_disclosure": True, "transfer_mechanism": "informal_email"},
        False,
        "sg-pdpa-transfer-limitation",
        id="10-fail-transfer-missing-comparable-protection",
    ),
    pytest.param(
        {"cross_border_disclosure": True, "transfer_mechanism": "apec_cbpr"},
        True,
        None,
        id="11-pass-transfer-apec-cbpr",
    ),
    pytest.param(
        {"tax_records_retention_years": 4, "accounting_software_migrated": True, "prior_records_retrievable": False},
        False,
        "sg-iras-tax-record-keeping",
        id="12-fail-iras-under-5y-and-unretrievable-migration",
    ),
]


@pytest.mark.parametrize("overrides,expected_compliant,expected_failed_rule", SG_EVAL_CASES)
def test_sg_fixed_eval_matrix(
    overrides: Dict[str, Any],
    expected_compliant: bool,
    expected_failed_rule: str | None,
) -> None:
    state = _compliant_sg_state()
    state.update(overrides)
    report = evaluate_country_compliance("sg", state, timezone="Asia/Singapore")
    assert report.passed is expected_compliant
    statuses = {entry.rule_id: entry for entry in report.clause_results}
    if expected_failed_rule is not None:
        assert statuses[expected_failed_rule].passed is False
    else:
        assert all(entry.passed for entry in report.clause_results)
