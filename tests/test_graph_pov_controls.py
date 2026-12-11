from __future__ import annotations

import json
import subprocess
import sys
import pytest

from sentinel import GraphControlError, evaluate_graph_pov_controls, evaluate_graph_pov_suite


def _valid_spec(**overrides):
    spec = {
        "pov_id": "bfsi-fraud-ring-pov",
        "cluster_id": "graph-clus-01",
        "role": "analyst",
        "pii_labels": ["Customer", "Account"],
        "pii_masked": True,
        "audit_sink_enabled": True,
        "cloud": {"provider": "aws", "primary_region": "ap-south-1", "backup_region": "ap-southeast-1"},
        "topology": {"max_lag_seconds": 1.2, "quorum_replicas": 3},
        "queries": [
            {
                "name": "fraud_ring_hops",
                "cypher": "MATCH (c:Customer)-[:OWNS]->(a:Account)-[:SENT*1..4]->(t:Account) RETURN c, a LIMIT 50",
                "max_hops": 4,
                "indexed_properties": ["customer_id", "account_id"],
                "match_keys": ["customer_id"],
                "max_p95_ms": 48.0,
            }
        ],
        "roi": {"baseline_ms": 620.0, "graph_ms": 28.0},
    }
    spec.update(overrides)
    return spec


def test_1_normal_case_passes_all_8_controls_and_writes_evidence(tmp_path):
    ev_path = tmp_path / "evidence.json"
    report = evaluate_graph_pov_controls(_valid_spec(), evidence_out=ev_path)
    assert report.passed is True
    assert report.controls_checked == 8
    assert report.controls_passed == 8
    assert ev_path.exists()
    data = json.loads(ev_path.read_text(encoding="utf-8"))
    assert data["pov_id"] == "bfsi-fraud-ring-pov"
    assert len(data["outcomes"]) == 8


def test_2_empty_input_raises_empty_input():
    for bad in (None, _valid_spec(pov_id="  "), _valid_spec(queries=[]), _valid_spec(topology={})):
        with pytest.raises(GraphControlError) as exc:
            evaluate_graph_pov_controls(bad)
        assert exc.value.code == "EMPTY_INPUT"


def test_3_malformed_input_raises_malformed_spec():
    for bad in (
        _valid_spec(role="guest_invalid"),
        _valid_spec(cloud={"provider": "unknown_cloud", "primary_region": "us-1", "backup_region": "us-2"}),
        _valid_spec(queries="MATCH (n) RETURN n"),
    ):
        with pytest.raises(GraphControlError) as exc:
            evaluate_graph_pov_controls(bad)
        assert exc.value.code == "MALFORMED_SPEC"


def test_4_boundary_values_lag_quorum_hops_and_out_of_range():
    ok = evaluate_graph_pov_controls(
        _valid_spec(
            topology={"max_lag_seconds": 5.0, "quorum_replicas": 2},
            queries=[{"name": "q1", "cypher": "MATCH (a:Customer)-[:T*1..6]->(b) RETURN a LIMIT 10", "max_hops": 6, "indexed_properties": ["id"], "match_keys": ["id"], "max_p95_ms": 120.0}],
        )
    )
    assert ok.passed is True

    fail = evaluate_graph_pov_controls(
        _valid_spec(
            topology={"max_lag_seconds": 5.1, "quorum_replicas": 1},
            queries=[{"name": "q1", "cypher": "MATCH (a:Customer)-[:T*1..7]->(b) RETURN a LIMIT 10", "max_hops": 7, "indexed_properties": ["id"], "match_keys": ["id"], "max_p95_ms": 121.0}],
        )
    )
    assert fail.passed is False
    failed_ids = {o.control_id for o in fail.outcomes if not o.passed}
    assert {"CTRL-03", "CTRL-04", "CTRL-05"}.issubset(failed_ids)

    with pytest.raises(GraphControlError) as exc:
        evaluate_graph_pov_controls(_valid_spec(roi={"baseline_ms": -5.0, "graph_ms": 10.0}))
    assert exc.value.code == "OUT_OF_RANGE"


def test_5_dependency_failure_wraps_probe_error():
    def broken_probe(_cluster_id: str) -> dict:
        raise TimeoutError("graph cluster telemetry timed out after 5s")

    with pytest.raises(GraphControlError) as exc:
        evaluate_graph_pov_controls(_valid_spec(), telemetry_probe=broken_probe)
    assert exc.value.code == "DEPENDENCY_FAILURE"
    assert isinstance(exc.value.__cause__, TimeoutError)


def test_6_property_clauses_present_and_eval_suite_hits_8_of_8():
    unmasked = evaluate_graph_pov_controls(
        _valid_spec(pii_masked=False, audit_sink_enabled=False, role="superuser")
    )
    assert unmasked.passed is False
    for out in unmasked.outcomes:
        assert out.clause.strip()
        assert out.source.startswith("https://") or out.source.startswith("Clause")
        if not out.passed:
            assert out.why and out.remediation

    summary = evaluate_graph_pov_suite()
    assert summary["controls_per_spec"] == 8
    assert summary["naive_checked_total"] == 12
    assert summary["guarded_checked_total"] == 48
    assert summary["specs_total"] == 6

    proc = subprocess.run([sys.executable, "-m", "sentinel.graph_pov_controls", "--eval"], capture_output=True, text=True, check=True)
    parsed = json.loads(proc.stdout)
    assert parsed["guarded_checked_total"] == 48
