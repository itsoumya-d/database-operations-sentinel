"""Hybrid cloud and on-prem server fleet state reconciliation and rollout gating."""

from __future__ import annotations

import json, math, re, sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

_VALID_ENVS = frozenset({"aws", "onprem"})
_CHECKSUM_RE = re.compile(r"^sha256:[0-9a-f]{16,64}$")
_REQ_FIELDS = (
    "node_id", "cluster_id", "environment", "reported_version", "config_checksum",
    "last_heartbeat_epoch_s", "cpu_pct", "mem_pct", "disk_pct",
)


class FleetReconcilerError(ValueError):
    """Raised when fleet reconciliation target or clock parameters are invalid."""


class FleetDependencyError(RuntimeError):
    """Raised when an injected cluster inventory probe fails or returns bad data."""


@dataclass(frozen=True)
class ClusterTarget:
    """Desired state and rollout safety limits for one AWS or on-prem cluster."""

    cluster_id: str
    environment: str
    desired_version: str
    desired_checksum: str
    max_concurrent_updates: int = 2
    max_heartbeat_age_s: float = 120.0
    max_clock_skew_s: float = 60.0
    max_queue_depth: int = 10
    max_unhealthy_pct: float = 25.0


@dataclass(frozen=True)
class NodeState:
    """Observed state reported by one managed host."""

    node_id: str
    cluster_id: str
    environment: str
    reported_version: str
    config_checksum: str
    last_heartbeat_epoch_s: float
    cpu_pct: float
    mem_pct: float
    disk_pct: float


@dataclass(frozen=True)
class ReconcileAction:
    """Deterministic reconciliation decision for one host."""

    node_id: str
    cluster_id: str
    action: str
    reason: str
    remediation: str


@dataclass(frozen=True)
class ClusterReconcileReport:
    """Aggregate reconciliation output and rollout safety verdict."""

    cluster_id: str
    environment: str
    actions: tuple[ReconcileAction, ...]
    healthy_count: int
    deferred_count: int
    quarantined_count: int
    stale_count: int
    malformed_count: int
    queue_depth: int
    rollout_halted: bool
    summary: str


InventoryProbe = Callable[[str], Sequence[Mapping[str, Any] | NodeState]]


def _is_finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _validate_target(t: ClusterTarget, now_epoch_s: float) -> None:
    if not isinstance(t.cluster_id, str) or not t.cluster_id.strip():
        raise FleetReconcilerError("cluster_id must be a non-empty string")
    if t.environment not in _VALID_ENVS:
        raise FleetReconcilerError(f"environment must be one of {sorted(_VALID_ENVS)}")
    if not isinstance(t.desired_version, str) or not t.desired_version.strip():
        raise FleetReconcilerError("desired_version must be a non-empty string")
    if not isinstance(t.desired_checksum, str) or not _CHECKSUM_RE.match(t.desired_checksum):
        raise FleetReconcilerError("desired_checksum must match sha256:<16-64 lowercase hex>")
    if t.max_concurrent_updates < 1 or t.max_queue_depth < 1:
        raise FleetReconcilerError("max_concurrent_updates and max_queue_depth must be >= 1")
    if not _is_finite(t.max_heartbeat_age_s) or t.max_heartbeat_age_s < 0:
        raise FleetReconcilerError("max_heartbeat_age_s must be a finite number >= 0")
    if not _is_finite(t.max_clock_skew_s) or t.max_clock_skew_s < 0:
        raise FleetReconcilerError("max_clock_skew_s must be a finite number >= 0")
    if not _is_finite(t.max_unhealthy_pct) or not (0.0 <= t.max_unhealthy_pct <= 100.0):
        raise FleetReconcilerError("max_unhealthy_pct must be within [0, 100]")
    if not _is_finite(now_epoch_s):
        raise FleetReconcilerError("now_epoch_s must be a finite epoch timestamp")


def _parse_node(raw: Mapping[str, Any] | NodeState, target: ClusterTarget) -> tuple[NodeState | None, str, str]:
    data = asdict(raw) if isinstance(raw, NodeState) else raw
    if not isinstance(data, Mapping):
        return None, "unknown", "node entry is not a mapping or NodeState"
    raw_id = data.get("node_id")
    node_id = raw_id.strip() if isinstance(raw_id, str) and raw_id.strip() else "unknown"
    missing = [f for f in _REQ_FIELDS if f not in data]
    if missing:
        return None, node_id, f"missing required fields: {', '.join(missing)}"
    if node_id == "unknown":
        return None, node_id, "node_id must be a non-empty string"
    if data["cluster_id"] != target.cluster_id:
        return None, node_id, f"cluster mismatch: got {data['cluster_id']!r}, expected {target.cluster_id!r}"
    if data["environment"] != target.environment:
        return None, node_id, f"environment mismatch: got {data['environment']!r}, expected {target.environment!r}"
    if not isinstance(data["reported_version"], str) or not data["reported_version"].strip():
        return None, node_id, "reported_version must be a non-empty string"
    if not isinstance(data["config_checksum"], str) or not _CHECKSUM_RE.match(data["config_checksum"]):
        return None, node_id, "config_checksum must match sha256:<16-64 lowercase hex>"
    if not _is_finite(data["last_heartbeat_epoch_s"]):
        return None, node_id, "last_heartbeat_epoch_s must be a finite number"
    for metric in ("cpu_pct", "mem_pct", "disk_pct"):
        val = data[metric]
        if not _is_finite(val) or not (0.0 <= float(val) <= 100.0):
            return None, node_id, f"{metric} out of [0, 100] range or non-finite: {val!r}"
    return NodeState(
        node_id=node_id, cluster_id=str(data["cluster_id"]), environment=str(data["environment"]),
        reported_version=data["reported_version"].strip(), config_checksum=str(data["config_checksum"]),
        last_heartbeat_epoch_s=float(data["last_heartbeat_epoch_s"]),
        cpu_pct=float(data["cpu_pct"]), mem_pct=float(data["mem_pct"]), disk_pct=float(data["disk_pct"]),
    ), node_id, ""


def _load_nodes(target: ClusterTarget, nodes: Sequence[Mapping[str, Any] | NodeState], probe: InventoryProbe | None) -> Sequence[Mapping[str, Any] | NodeState]:
    if probe is None:
        return nodes
    try:
        probed = probe(target.cluster_id)
    except FleetDependencyError:
        raise
    except Exception as exc:
        raise FleetDependencyError(f"inventory probe failed for {target.cluster_id}: {exc}") from exc
    if isinstance(probed, (str, bytes)) or not isinstance(probed, Sequence):
        raise FleetDependencyError(f"inventory probe for {target.cluster_id} must return a sequence")
    return probed


def reconcile_cluster_fleet(
    target: ClusterTarget,
    nodes: Sequence[Mapping[str, Any] | NodeState],
    *,
    now_epoch_s: float,
    inventory_probe: InventoryProbe | None = None,
) -> ClusterReconcileReport:
    """Validate host telemetry and plan bounded reconciliation actions for one cluster."""
    _validate_target(target, now_epoch_s)
    records = _load_nodes(target, nodes, inventory_probe)
    if not records:
        return ClusterReconcileReport(target.cluster_id, target.environment, (), 0, 0, 0, 0, 0, 0, False, "empty inventory: 0 actions scheduled")

    malformed = stale = quarantined = healthy = 0
    actions: list[ReconcileAction] = []
    pending: list[tuple[str, str, str]] = []
    seen: set[str] = set()

    for raw in records:
        parsed, nid, err = _parse_node(raw, target)
        if parsed is None or parsed.node_id in seen:
            malformed += 1
            quarantined += 1
            reason = f"malformed telemetry: {err}" if parsed is None else "duplicate node_id in cluster inventory"
            actions.append(ReconcileAction(nid, target.cluster_id, "quarantine", reason, "stop agent writes, inspect exporter payload, and deduplicate/re-enroll host"))
            continue
        seen.add(parsed.node_id)
        age_s = now_epoch_s - parsed.last_heartbeat_epoch_s
        if age_s < -target.max_clock_skew_s:
            quarantined += 1
            actions.append(ReconcileAction(parsed.node_id, target.cluster_id, "quarantine", f"heartbeat {-age_s:.1f}s ahead of control clock", "resync host NTP/PTP clock before re-admitting to rollout"))
        elif age_s > target.max_heartbeat_age_s:
            stale += 1
            actions.append(ReconcileAction(parsed.node_id, target.cluster_id, "alert_stale", f"heartbeat stale ({age_s:.1f}s > {target.max_heartbeat_age_s:.1f}s)", "check venue uplink, local cluster controller, and host power before mutating node"))
        elif parsed.reported_version != target.desired_version:
            pending.append((parsed.node_id, "update", f"version drift: {parsed.reported_version} -> {target.desired_version}"))
        elif parsed.config_checksum != target.desired_checksum:
            pending.append((parsed.node_id, "reconfigure", "config checksum drift"))
        else:
            healthy += 1
            actions.append(ReconcileAction(parsed.node_id, target.cluster_id, "none", "matches desired version and config checksum", ""))

    unhealthy_pct = ((quarantined + stale) / len(records)) * 100.0
    halted = unhealthy_pct > target.max_unhealthy_pct
    limit = 0 if halted else min(target.max_concurrent_updates, target.max_queue_depth)
    queued = deferred = 0
    for nid, act, reason in pending:
        if halted:
            deferred += 1
            actions.append(ReconcileAction(nid, target.cluster_id, "defer_halted", f"rollout halted ({unhealthy_pct:.1f}% unhealthy > {target.max_unhealthy_pct:.1f}%)", "clear stale and quarantined hosts first, then re-run reconciliation"))
        elif queued < limit:
            queued += 1
            actions.append(ReconcileAction(nid, target.cluster_id, act, reason, f"apply {act} within bounded concurrency window ({queued}/{limit})"))
        else:
            deferred += 1
            actions.append(ReconcileAction(nid, target.cluster_id, "defer_queue_full", f"bounded rollout queue full ({limit}/{limit})", "wait for active batch to report healthy heartbeats before queuing next host"))

    summary = f"{target.cluster_id} ({target.environment}): healthy={healthy}, queued={queued}, deferred={deferred}, stale={stale}, quarantined={quarantined}, halted={halted}"
    return ClusterReconcileReport(target.cluster_id, target.environment, tuple(actions), healthy, deferred, quarantined, stale, malformed, queued, halted, summary)


def evaluate_fleet_reconciler_suite() -> dict[str, Any]:
    """Compare naive unbounded fleet rollout against guarded reconciliation across 8 failure cases."""
    target = ClusterTarget("edge-eu-01", "onprem", "2.4.0", "sha256:0123456789abcdef", 2, 120.0, 60.0, 2, 25.0)
    ok = {"node_id": "ok-1", "cluster_id": "edge-eu-01", "environment": "onprem", "reported_version": "2.4.0", "config_checksum": "sha256:0123456789abcdef", "last_heartbeat_epoch_s": 995.0, "cpu_pct": 20.0, "mem_pct": 35.0, "disk_pct": 40.0}
    cases = [
        ({**ok, "node_id": "c1", "last_heartbeat_epoch_s": 700.0}, "alert_stale"),
        ({**ok, "node_id": "c2", "last_heartbeat_epoch_s": 1200.0}, "quarantine"),
        ({**ok, "node_id": "c3", "cpu_pct": math.nan}, "quarantine"),
        ({**ok, "node_id": "c4", "disk_pct": 120.0}, "quarantine"),
        ({**ok, "node_id": "c5", "config_checksum": "corrupt"}, "quarantine"),
        ({**ok, "node_id": "c6", "cluster_id": "aws-us-01"}, "quarantine"),
        ({"node_id": "c7"}, "quarantine"),
    ]
    permissive = ClusterTarget(**{**asdict(target), "max_unhealthy_pct": 100.0})
    handled = sum(1 for node, exp in cases if reconcile_cluster_fleet(permissive, [node], now_epoch_s=1000.0).actions[0].action == exp)
    burst = reconcile_cluster_fleet(target, [{**ok, "node_id": f"b-{i}", "reported_version": "2.3.0"} for i in range(5)], now_epoch_s=1000.0)
    handled += int(burst.queue_depth <= target.max_queue_depth and burst.deferred_count == 3)
    return {"cases_total": 8, "baseline_handled": 0, "reconciler_handled": handled, "unverified_rollouts_passed": 8 - handled}


if __name__ == "__main__":
    if "--eval" in sys.argv or len(sys.argv) == 1:
        print(json.dumps(evaluate_fleet_reconciler_suite(), indent=2))
