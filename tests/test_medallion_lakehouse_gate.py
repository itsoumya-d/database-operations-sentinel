"""Tests for Medallion Lakehouse, Unity/catalog governance, compaction, and cost gate."""
from __future__ import annotations

import pytest

from sentinel.medallion_lakehouse_gate import (
    LakehouseGovernanceError,
    MedallionPolicy,
    evaluate_medallion_suite,
    run_medallion_gate,
)


def _sample_rows() -> list[dict]:
    return [
        {
            "record_id": "rec-100",
            "domain": "pricing",
            "amount_minor": 42000,
            "policy_holder": "alice@example.org",
        },
        {
            "record_id": "rec-101",
            "domain": "underwriting",
            "amount_minor": 18500,
            "policy_holder": "bob@example.org",
        },
        {
            "record_id": "rec-102",
            "domain": "claims",
            "amount_minor": 9500,
            "policy_holder": "carol@example.org",
        },
    ]


def test_normal_medallion_bronze_silver_gold_and_pii_masking() -> None:
    emitted: list[dict] = []
    policy = MedallionPolicy(
        catalog_role="role_lakehouse_writer",
        masking_enabled=True,
        max_small_files=24,
        compute_budget_usd=250.0,
    )
    rep = run_medallion_gate(
        _sample_rows(),
        policy=policy,
        partition_files=8,
        estimated_compute_usd=110.0,
        gold_sink=emitted.append,
    )
    assert rep.passed is True
    assert rep.rows_in == 3
    assert rep.rows_out == 3
    assert rep.rows_rejected == 0
    assert rep.domain_totals_minor == {"claims": 9500, "pricing": 42000, "underwriting": 18500}
    assert len(emitted) == 1
    assert emitted[0]["masked_holders"] == 3
    assert all("@" not in tok for tok in emitted[0]["sample_tokens"])


def test_empty_inputs_raise_coded_error() -> None:
    with pytest.raises(LakehouseGovernanceError) as exc1:
        run_medallion_gate([], policy=MedallionPolicy())
    assert exc1.value.code == "EMPTY_INPUT"

    with pytest.raises(LakehouseGovernanceError) as exc2:
        run_medallion_gate(_sample_rows(), policy=MedallionPolicy(catalog_role=""))
    assert exc2.value.code == "GOVERNANCE_POLICY_ERROR"


def test_malformed_rows_and_bool_amounts_rejected() -> None:
    with pytest.raises(LakehouseGovernanceError) as exc:
        run_medallion_gate("not-a-list")
    assert exc.value.code == "MALFORMED_RECORD"

    rows = [
        {"record_id": "ok-1", "domain": "claims", "amount_minor": 500, "policy_holder": "u1@x.com"},
        {"record_id": "bad-bool", "domain": "claims", "amount_minor": True, "policy_holder": "u2@x.com"},
        {"record_id": "bad-float", "domain": "pricing", "amount_minor": 12.5, "policy_holder": "u3@x.com"},
        {"record_id": "bad-domain", "domain": "unknown", "amount_minor": 100, "policy_holder": "u4@x.com"},
    ]
    rep = run_medallion_gate(rows, policy=MedallionPolicy(max_reject_ratio=0.80))
    assert rep.rows_in == 4
    assert rep.rows_out == 1
    assert rep.rows_rejected == 3


def test_boundary_compaction_compute_budget_and_masking() -> None:
    pol = MedallionPolicy(max_small_files=10, compute_budget_usd=100.0, masking_enabled=True)
    ok_boundary = run_medallion_gate(_sample_rows(), policy=pol, partition_files=10, estimated_compute_usd=100.0)
    assert ok_boundary.passed is True

    over_files = run_medallion_gate(_sample_rows(), policy=pol, partition_files=11, estimated_compute_usd=90.0)
    assert over_files.passed is False
    assert "COMPACTION_SKEW" in over_files.governance_violations

    over_cost = run_medallion_gate(_sample_rows(), policy=pol, partition_files=5, estimated_compute_usd=100.01)
    assert over_cost.passed is False
    assert "COMPUTE_BUDGET_EXCEEDED" in over_cost.governance_violations


def test_dependency_sink_failure_raises_actionable_error() -> None:
    def broken_sink(_payload: dict) -> None:
        raise RuntimeError("unity catalog delta commit timeout")

    with pytest.raises(LakehouseGovernanceError) as exc:
        run_medallion_gate(_sample_rows(), gold_sink=broken_sink)
    assert exc.value.code == "DEPENDENCY_FAILURE"
    assert "timeout" in str(exc.value)


def test_property_idempotence_conservation_and_1000_row_benchmark() -> None:
    dup_rows = _sample_rows() + _sample_rows()
    r1 = run_medallion_gate(dup_rows)
    r2 = run_medallion_gate(dup_rows)
    assert r1.rows_in == r1.rows_out + r1.rows_rejected == 6
    assert r1.rows_out == 3
    assert r1.domain_totals_minor == r2.domain_totals_minor

    bench = evaluate_medallion_suite(1000)
    assert bench["rows_in"] == 1000
    assert bench["rows_in"] == bench["rows_out"] + bench["rows_rejected"]
    assert bench["rows_out"] == 860
    assert bench["leaked_after"] == 0
