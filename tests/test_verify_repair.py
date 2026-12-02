"""Tests for declarative rubric verify-and-repair loop."""

import copy
import json
import pytest

from sentinel import (
    ClusterHealthReport,
    DatabaseEngineType,
    FailoverRecommendation,
    NodeRole,
    NodeTelemetry,
    OutputRepairLoop,
    OutputVerifier,
    SyncState,
    format_health_report_json,
    load_rubric,
    repair_output,
    verify_output,
)


def _healthy_payload() -> dict:
    report = ClusterHealthReport(
        cluster_id="pg-prod-01",
        engine=DatabaseEngineType.POSTGRESQL,
        primary_node_id="pg-prim-1",
        is_primary_alive=True,
        is_primary_saturated=False,
        recommendation=FailoverRecommendation.PROMOTE_REPLICA,
        recommended_target_node_id="pg-standby-1",
        candidate_replicas=[
            NodeTelemetry(
                node_id="pg-standby-1",
                engine=DatabaseEngineType.POSTGRESQL,
                role=NodeRole.STANDBY,
                is_alive=True,
                sync_state=SyncState.SYNCHRONIZED,
                replication_lag_seconds=0.1,
                connection_utilization_pct=45.0,
                transaction_log_used_pct=12.0,
            )
        ],
        rationale="Standby meets zero-RPO threshold.",
        timestamp_iso="2026-12-01T10:00:00Z",
    )
    return json.loads(format_health_report_json(report))


def test_mechanical_broken_fixture_repairs_and_passes(tmp_path):
    broken = {
        "cluster_id": "pg-prod-01",
        "engine": "POSTGRESQL",
        "timestamp_iso": "2026-12-01T10:00:00",
        "primary": {"node_id": "pg-prim-1", "is_alive": "false"},
        "governance": {
            "recommendation": "PROMOTE_REPLICA",
            "recommended_target_node_id": "pg-standby-1",
            "rationale": "Primary down; promote healthy replica.",
        },
        "replicas_evaluated": [
            {
                "node_id": "pg-standby-1",
                "role": "STANDBY",
                "is_alive": True,
                "sync_state": "SYNCHRONIZED",
                "replication_lag_seconds": -1.5,
                "connection_utilization_pct": 142.5,
                "transaction_log_used_pct": 12.0,
            }
        ],
    }
    initial = verify_output(broken)
    assert initial.score < initial.threshold
    assert initial.passed is False

    ledger_file = tmp_path / "verify_ledger.jsonl"
    result = repair_output(broken, ledger_path=ledger_file)
    assert result.passed is True
    assert result.score_before == initial.score
    assert result.score_after == 100
    assert 1 <= result.rounds <= 3
    assert result.reported_issues == []
    assert result.output["engine"] == "postgresql"
    assert result.output["timestamp_iso"] == "2026-12-01T10:00:00Z"
    assert result.output["primary"]["is_saturated"] is False
    assert result.output["replicas_evaluated"][0]["connection_utilization_pct"] == 100.0
    assert result.output["replicas_evaluated"][0]["replication_lag_seconds"] == 0.0
    lines = ledger_file.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == result.rounds
    assert json.loads(lines[0])["score_after"] == 100


def test_non_mechanical_fault_reported_and_left_untouched():
    payload = _healthy_payload()
    payload["cluster_id"] = ""
    payload["governance"]["recommended_target_node_id"] = "missing-node"
    snapshot = copy.deepcopy(payload)

    res = OutputRepairLoop().run(payload)
    assert res.passed is False
    assert res.score_after == 65
    assert res.fixes_applied == []
    assert res.output == snapshot
    assert len(res.reported_issues) == 2


def test_empty_and_malformed_input_raises_clear_errors(tmp_path):
    with pytest.raises(ValueError, match="payload must be a dictionary"):
        verify_output(None)  # type: ignore[arg-type]

    bad_rubric = tmp_path / "bad_rubric.json"
    bad_rubric.write_text(json.dumps({"checks": [{"id": "timestamp_utc_iso", "weight": 50}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="must sum to 100"):
        load_rubric(bad_rubric)


def test_boundary_max_rounds_and_threshold_clamping():
    payload = _healthy_payload()
    payload["replicas_evaluated"][0]["connection_utilization_pct"] = 100.0
    payload["replicas_evaluated"][0]["transaction_log_used_pct"] = 0.0
    payload["replicas_evaluated"][0]["replication_lag_seconds"] = 0.0

    check = OutputVerifier().verify(payload)
    assert check.score == 100
    assert check.passed is True

    loop = OutputRepairLoop(max_rounds=3)
    res = loop.run(payload)
    assert res.rounds == 0
    assert res.ledger == []


def test_missing_rubric_fails_cleanly(tmp_path):
    with pytest.raises(FileNotFoundError, match="Rubric file not found"):
        OutputVerifier(rubric_path=tmp_path / "missing.json")


def test_idempotence_invariant_on_passing_report():
    healthy = _healthy_payload()
    first = verify_output(healthy)
    repaired = repair_output(healthy)
    assert first.score == 100
    assert repaired.score_before == 100
    assert repaired.score_after == 100
    assert repaired.output == healthy
