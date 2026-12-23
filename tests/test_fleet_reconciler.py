"""Tests for hybrid cloud and on-prem fleet state reconciliation."""

from __future__ import annotations

import math

import pytest

from sentinel.fleet_reconciler import (
    ClusterTarget,
    FleetDependencyError,
    FleetReconcilerError,
    NodeState,
    evaluate_fleet_reconciler_suite,
    reconcile_cluster_fleet,
)


def _target(**overrides: object) -> ClusterTarget:
    base = dict(
        cluster_id="edge-ber-01",
        environment="onprem",
        desired_version="2.4.0",
        desired_checksum="sha256:0123456789abcdef",
        max_concurrent_updates=2,
        max_heartbeat_age_s=120.0,
        max_clock_skew_s=60.0,
        max_queue_depth=4,
        max_unhealthy_pct=50.0,
    )
    base.update(overrides)
    return ClusterTarget(**base)  # type: ignore[arg-type]


def _node(node_id: str, **overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "node_id": node_id,
        "cluster_id": "edge-ber-01",
        "environment": "onprem",
        "reported_version": "2.4.0",
        "config_checksum": "sha256:0123456789abcdef",
        "last_heartbeat_epoch_s": 990.0,
        "cpu_pct": 25.0,
        "mem_pct": 40.0,
        "disk_pct": 30.0,
    }
    base.update(overrides)
    return base


def test_normal_case_healthy_update_and_drift_reconfigure() -> None:
    target = _target(max_concurrent_updates=2, max_queue_depth=4)
    nodes = [
        _node("n-ok"),
        _node("n-upd", reported_version="2.3.1"),
        _node("n-drift", config_checksum="sha256:fedcba9876543210"),
    ]
    report = reconcile_cluster_fleet(target, nodes, now_epoch_s=1000.0)
    by_id = {a.node_id: a for a in report.actions}

    assert report.healthy_count == 1
    assert report.rollout_halted is False
    assert report.queue_depth == 2
    assert by_id["n-ok"].action == "none"
    assert by_id["n-upd"].action == "update"
    assert by_id["n-drift"].action == "reconfigure"


def test_empty_input_returns_empty_report_without_halt() -> None:
    report = reconcile_cluster_fleet(_target(), [], now_epoch_s=1000.0)

    assert report.actions == ()
    assert report.healthy_count == 0
    assert report.queue_depth == 0
    assert report.rollout_halted is False


def test_malformed_and_garbage_telemetry_quarantined() -> None:
    target = _target(max_unhealthy_pct=80.0)
    nodes = [
        _node("n-nan", cpu_pct=math.nan),
        _node("n-over", disk_pct=140.0),
        _node("n-bad-ck", config_checksum="not-a-sha"),
        _node("n-wrong-cluster", cluster_id="aws-eu-01"),
        {"environment": "onprem"},  # missing node_id
    ]
    report = reconcile_cluster_fleet(target, nodes, now_epoch_s=1000.0)

    assert report.malformed_count == 5
    assert report.healthy_count == 0
    assert all(a.action == "quarantine" for a in report.actions)
    assert all(a.remediation for a in report.actions)


def test_boundary_heartbeat_skew_and_concurrency_cap() -> None:
    target = _target(
        max_concurrent_updates=1,
        max_heartbeat_age_s=120.0,
        max_clock_skew_s=60.0,
        max_queue_depth=2,
        max_unhealthy_pct=75.0,
    )
    nodes = [
        _node("n-exact-age", last_heartbeat_epoch_s=880.0, reported_version="2.3.0"),
        _node("n-exact-skew", last_heartbeat_epoch_s=1060.0, reported_version="2.3.0"),
        _node("n-past-skew", last_heartbeat_epoch_s=1061.0),
    ]
    report = reconcile_cluster_fleet(target, nodes, now_epoch_s=1000.0)
    by_id = {a.node_id: a for a in report.actions}

    assert by_id["n-exact-age"].action == "update"
    assert by_id["n-exact-skew"].action == "defer_queue_full"
    assert by_id["n-past-skew"].action == "quarantine"
    assert report.queue_depth == 1
    assert report.deferred_count == 1
    assert report.quarantined_count == 1


def test_silent_node_triggers_actionable_stale_alert() -> None:
    target = _target(max_unhealthy_pct=60.0)
    nodes = [
        NodeState(
            node_id="n-silent",
            cluster_id="edge-ber-01",
            environment="onprem",
            reported_version="2.4.0",
            config_checksum="sha256:0123456789abcdef",
            last_heartbeat_epoch_s=800.0,
            cpu_pct=15.0,
            mem_pct=20.0,
            disk_pct=25.0,
        ),
        _node("n-healthy"),
    ]
    report = reconcile_cluster_fleet(target, nodes, now_epoch_s=1000.0)
    by_id = {a.node_id: a for a in report.actions}

    assert report.stale_count == 1
    assert by_id["n-silent"].action == "alert_stale"
    assert "uplink" in by_id["n-silent"].remediation.lower()


def test_dependency_probe_failure_raises_clear_error() -> None:
    def broken_probe(cluster_id: str) -> list[dict[str, object]]:
        raise TimeoutError(f"control plane timeout for {cluster_id}")

    with pytest.raises(FleetDependencyError, match="control plane timeout"):
        reconcile_cluster_fleet(
            _target(),
            [],
            now_epoch_s=1000.0,
            inventory_probe=broken_probe,
        )

    with pytest.raises(FleetDependencyError, match="sequence"):
        reconcile_cluster_fleet(
            _target(),
            [],
            now_epoch_s=1000.0,
            inventory_probe=lambda _cid: "bad-payload",  # type: ignore[arg-type,return-value]
        )

    with pytest.raises(FleetReconcilerError, match="max_queue_depth"):
        reconcile_cluster_fleet(_target(max_queue_depth=0), [], now_epoch_s=1000.0)


def test_property_queue_never_exceeds_limit_and_actions_cover_all_nodes() -> None:
    target = _target(max_concurrent_updates=3, max_queue_depth=2, max_unhealthy_pct=50.0)
    nodes = [_node(f"n-{i}", reported_version="2.3.0") for i in range(10)]
    report = reconcile_cluster_fleet(target, nodes, now_epoch_s=1000.0)

    active_mutations = [a for a in report.actions if a.action in {"update", "reconfigure"}]
    assert len(report.actions) == len(nodes)
    assert len(active_mutations) == report.queue_depth
    assert report.queue_depth <= min(target.max_concurrent_updates, target.max_queue_depth)


def test_eval_suite_measures_before_after_improvement() -> None:
    result = evaluate_fleet_reconciler_suite()

    assert result["cases_total"] == 8
    assert result["baseline_handled"] == 0
    assert result["reconciler_handled"] == 8
    assert result["unverified_rollouts_passed"] == 0
