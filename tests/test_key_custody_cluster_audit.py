"""Tests for isolated signing-cluster and key-custody compliance auditing."""

from __future__ import annotations

import json

import pytest

from sentinel.key_custody_cluster_audit import (
    AuditPolicy,
    CustodyAuditError,
    CustodyDependencyError,
    audit_custody_cluster,
    audit_custody_fleet,
    evaluate_custody_audit_suite,
    main,
)


def _cluster(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "cluster_id": "warm-sg-01",
        "tier": "warm",
        "dedicated_node_group": True,
        "hsm_kms_backed": True,
        "network_isolated": True,
        "terraform_managed": True,
        "terraform_drift_detected": False,
        "least_privilege_iam": True,
        "audit_logging_enabled": True,
        "replicas": 2,
        "signing_quorum_m": 2,
        "signing_quorum_n": 3,
        "key_rotation_days": 60,
    }
    base.update(overrides)
    return base


def test_normal_case_compliant_and_non_compliant_clusters() -> None:
    ok = audit_custody_cluster(_cluster())
    assert ok.compliant is True
    assert ok.failed_controls == 0

    bad = audit_custody_cluster(_cluster(cluster_id="bad-01", hsm_kms_backed=False, network_isolated=False))
    assert bad.compliant is False
    failed_ids = {f.control_id for f in bad.findings if not f.passed}
    assert {"KEY-HSM-001", "KEY-NET-001"} == failed_ids


def test_empty_fleet_raises_error() -> None:
    with pytest.raises(CustodyAuditError, match="must not be empty"):
        audit_custody_fleet([])


def test_malformed_cluster_manifest_raises_error() -> None:
    with pytest.raises(CustodyAuditError, match="missing required fields"):
        audit_custody_cluster({"cluster_id": "broken"})
    with pytest.raises(CustodyAuditError, match="invalid tier"):
        audit_custody_cluster(_cluster(tier="public"))
    with pytest.raises(CustodyAuditError, match="must be a boolean"):
        audit_custody_cluster(_cluster(hsm_kms_backed="yes"))


def test_boundary_rotation_and_quorum_thresholds() -> None:
    policy = AuditPolicy(min_hot_replicas=2, max_key_rotation_days=90, min_cold_quorum_m=2)
    assert audit_custody_cluster(_cluster(key_rotation_days=90), policy=policy).compliant is True
    assert audit_custody_cluster(_cluster(key_rotation_days=91), policy=policy).compliant is False
    assert audit_custody_cluster(_cluster(tier="cold", replicas=1, signing_quorum_m=2, signing_quorum_n=3), policy=policy).compliant is True
    assert audit_custody_cluster(_cluster(tier="cold", replicas=1, signing_quorum_m=1, signing_quorum_n=3), policy=policy).compliant is False


def test_dependency_loader_failure_raises_clear_error() -> None:
    def _boom() -> list[dict[str, object]]:
        raise TimeoutError("cluster inventory API timed out")

    with pytest.raises(CustodyDependencyError, match="timed out"):
        audit_custody_fleet([], inventory_loader=_boom)

    with pytest.raises(CustodyDependencyError, match="sequence"):
        audit_custody_fleet([], inventory_loader=lambda: "bad-payload")  # type: ignore[arg-type,return-value]


def test_property_control_and_fleet_conservation() -> None:
    report = audit_custody_fleet([_cluster(cluster_id="a"), _cluster(cluster_id="b", terraform_drift_detected=True)])
    assert report["conservation_ok"] is True
    assert report["total_clusters"] == report["compliant"] + report["non_compliant"]
    for item in report["results"]:
        assert item["total_controls"] == item["passed_controls"] + item["failed_controls"]


def test_cli_eval_reports_baseline_vs_audited(capsys: pytest.CaptureFixture[str]) -> None:
    suite = evaluate_custody_audit_suite()
    assert suite["baseline_matched"] == 2
    assert suite["audited_matched"] == 6

    code = main(["--eval"])
    out = capsys.readouterr().out
    assert code == 0
    payload = json.loads(out)
    assert payload["total_cases"] == 6
    assert payload["audited_matched"] == 6
