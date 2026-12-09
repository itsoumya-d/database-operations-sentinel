"""Tests for India (in) DPDP Act 2023, CERT-In 70B Directions, and RBI storage rules."""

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


def _compliant_in_state() -> Dict[str, Any]:
    return {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "certin_notify_sla_hours": 6,
        "ict_log_retention_days": 180,
        "logs_stored_in_india": True,
        "ntp_synced_to_nic_or_npl": True,
        "personal_data_retention_expired": False,
        "processor_erasure_cascaded": True,
        "cross_border_disclosure": False,
        "destination_country": "us",
        "restricted_countries": [],
        "handles_payment_system_data": True,
        "payment_data_stored_in_india": True,
        "foreign_leg_processed": False,
        "foreign_copy_deleted": True,
        "foreign_return_hours": 0,
    }


def test_in_pack_metadata_and_operational_policy() -> None:
    pack = load_country_pack("in")
    assert "in" in list_countries()
    assert pack["country"] == "in"
    assert pack["country_name"] == "India"
    assert pack["checked_on"] == "2026-12-09"

    rules_by_id = {rule["id"]: rule for rule in pack["rules"]}
    assert set(rules_by_id) == {
        "in-dpdp-s8-5-security-safeguards",
        "in-certin-70b-incident-6h-and-logs-180d",
        "in-dpdp-s8-7-erasure-retention-limit",
        "in-dpdp-s16-cross-border-transfer",
        "in-rbi-payment-data-storage",
    }
    for rule in pack["rules"]:
        assert rule["checked_on"] == "2026-12-09"
        assert rule["source_url"].startswith(
            ("https://www.meity.gov.in/", "https://www.cert-in.org.in/", "https://www.rbi.org.in/")
        )
        assert rule["legal_basis"]
        assert rule["what_it_decides"]

    policy = FailoverPolicy.from_country("in", timezone="Asia/Kolkata")
    assert policy.country == "in"
    assert policy.max_replication_lag_seconds == 5.0
    assert policy.max_connection_utilization_pct == 85.0


def test_unknown_country_pack_still_refused() -> None:
    with pytest.raises(CountryPackError, match="Unknown country pack"):
        evaluate_country_compliance("xx", _compliant_in_state())


IN_EVAL_CASES = [
    pytest.param({}, True, None, id="01-baseline-compliant-in"),
    pytest.param(
        {"encryption_at_rest": False, "audit_logging": False},
        False,
        "in-dpdp-s8-5-security-safeguards",
        id="02-fail-dpdp-s8-5-missing-encryption-audit",
    ),
    pytest.param(
        {"tls_in_transit": False},
        False,
        "in-dpdp-s8-5-security-safeguards",
        id="03-fail-dpdp-s8-5-missing-tls",
    ),
    pytest.param(
        {"certin_notify_sla_hours": 7},
        False,
        "in-certin-70b-incident-6h-and-logs-180d",
        id="04-fail-certin-notify-sla-exceeds-6h",
    ),
    pytest.param(
        {"ict_log_retention_days": 179},
        False,
        "in-certin-70b-incident-6h-and-logs-180d",
        id="05-fail-certin-log-retention-under-180d",
    ),
    pytest.param(
        {"logs_stored_in_india": False, "ntp_synced_to_nic_or_npl": False},
        False,
        "in-certin-70b-incident-6h-and-logs-180d",
        id="06-fail-certin-logs-outside-india-or-unsynced-ntp",
    ),
    pytest.param(
        {"personal_data_retention_expired": True},
        False,
        "in-dpdp-s8-7-erasure-retention-limit",
        id="07-fail-dpdp-s8-7-retention-expired",
    ),
    pytest.param(
        {"processor_erasure_cascaded": False},
        False,
        "in-dpdp-s8-7-erasure-retention-limit",
        id="08-fail-dpdp-s8-7-processor-erasure-not-cascaded",
    ),
    pytest.param(
        {"cross_border_disclosure": True, "destination_country": "zz", "restricted_countries": ["zz"]},
        False,
        "in-dpdp-s16-cross-border-transfer",
        id="09-fail-dpdp-s16-restricted-destination-country",
    ),
    pytest.param(
        {"cross_border_disclosure": True, "destination_country": "sg", "restricted_countries": ["zz"]},
        True,
        None,
        id="10-pass-dpdp-s16-unrestricted-destination",
    ),
    pytest.param(
        {"handles_payment_system_data": True, "payment_data_stored_in_india": False},
        False,
        "in-rbi-payment-data-storage",
        id="11-fail-rbi-payment-data-stored-offshore",
    ),
    pytest.param(
        {"handles_payment_system_data": True, "foreign_leg_processed": True, "foreign_return_hours": 25, "foreign_copy_deleted": True},
        False,
        "in-rbi-payment-data-storage",
        id="12-fail-rbi-foreign-leg-exceeds-24h-return",
    ),
]


@pytest.mark.parametrize("overrides,expected_compliant,expected_failed_rule", IN_EVAL_CASES)
def test_in_fixed_eval_matrix(
    overrides: Dict[str, Any],
    expected_compliant: bool,
    expected_failed_rule: str | None,
) -> None:
    state = _compliant_in_state()
    state.update(overrides)
    report = evaluate_country_compliance("in", state, timezone="Asia/Kolkata")
    assert report.passed is expected_compliant
    statuses = {entry.rule_id: entry for entry in report.clause_results}
    if expected_failed_rule is not None:
        assert statuses[expected_failed_rule].passed is False
    else:
        assert all(entry.passed for entry in report.clause_results)
