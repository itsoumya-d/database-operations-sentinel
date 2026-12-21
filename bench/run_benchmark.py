"""Measured 12-scenario failover governance benchmark comparing naive promotion vs FailoverEvaluator."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

from sentinel.config import FailoverPolicy
from sentinel.engine import (
    DatabaseEngineType,
    FailoverRecommendation,
    NodeRole,
    NodeTelemetry,
    SyncState,
)
from sentinel.evaluator import FailoverEvaluator


@dataclass(frozen=True)
class BenchmarkScenario:
    """Deterministic cluster failure or steady-state test scenario."""

    scenario_id: str
    description: str
    engine: DatabaseEngineType
    primary: Optional[NodeTelemetry]
    replicas: List[NodeTelemetry]
    expected: FailoverRecommendation
    expected_target: Optional[str] = None
    policy: Optional[FailoverPolicy] = None


def _pg(node_id: str, **kw: Any) -> NodeTelemetry:
    return NodeTelemetry(node_id=node_id, engine=DatabaseEngineType.POSTGRESQL, **kw)


def _mssql(node_id: str, **kw: Any) -> NodeTelemetry:
    return NodeTelemetry(node_id=node_id, engine=DatabaseEngineType.SQL_SERVER, **kw)


def _az(node_id: str, **kw: Any) -> NodeTelemetry:
    return NodeTelemetry(node_id=node_id, engine=DatabaseEngineType.AZURE_SQL, **kw)


BENCHMARK_SCENARIOS: List[BenchmarkScenario] = [
    BenchmarkScenario(
        "pg-steady-state",
        "Healthy PostgreSQL cluster within all SLO thresholds",
        DatabaseEngineType.POSTGRESQL,
        _pg("pg-p1", role=NodeRole.PRIMARY, is_alive=True, connection_utilization_pct=42.0),
        [_pg("pg-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=0.1)],
        FailoverRecommendation.NONE_STEADY_STATE,
    ),
    BenchmarkScenario(
        "mssql-promote-lowest-lag",
        "Down SQL Server primary promotes lowest-lag synchronized replica",
        DatabaseEngineType.SQL_SERVER,
        _mssql("ms-p1", role=NodeRole.PRIMARY, is_alive=False),
        [
            _mssql("ms-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=1.2),
            _mssql("ms-r2", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=0.2),
        ],
        FailoverRecommendation.PROMOTE_REPLICA,
        expected_target="ms-r2",
    ),
    BenchmarkScenario(
        "pg-split-brain-quorum-block",
        "Primary down with zero live replicas blocks failover (split-brain guard)",
        DatabaseEngineType.POSTGRESQL,
        None,
        [_pg("pg-r1", role=NodeRole.STANDBY, is_alive=False)],
        FailoverRecommendation.BLOCKED_INSUFFICIENT_QUORUM,
    ),
    BenchmarkScenario(
        "az-primary-conn-saturation",
        "Azure SQL primary alive but connection pool saturated requires manual review",
        DatabaseEngineType.AZURE_SQL,
        _az("az-p1", role=NodeRole.PRIMARY, is_alive=True, connection_utilization_pct=93.0),
        [_az("az-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED)],
        FailoverRecommendation.DEGRADED_MANUAL_REVIEW_REQUIRED,
    ),
    BenchmarkScenario(
        "pg-tx-log-exhaustion",
        "PostgreSQL WAL / tx-log utilization saturated flags degraded review",
        DatabaseEngineType.POSTGRESQL,
        _pg("pg-p1", role=NodeRole.PRIMARY, is_alive=True, transaction_log_used_pct=93.5),
        [_pg("pg-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED)],
        FailoverRecommendation.DEGRADED_MANUAL_REVIEW_REQUIRED,
    ),
    BenchmarkScenario(
        "mssql-deadlock-storm",
        "SQL Server primary deadlock spike triggers degraded manual review",
        DatabaseEngineType.SQL_SERVER,
        _mssql("ms-p1", role=NodeRole.PRIMARY, is_alive=True, deadlocks_last_interval=15),
        [_mssql("ms-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED)],
        FailoverRecommendation.DEGRADED_MANUAL_REVIEW_REQUIRED,
    ),
    BenchmarkScenario(
        "pg-lag-slo-breach",
        "Primary down with live replica exceeding max replication lag blocks promotion",
        DatabaseEngineType.POSTGRESQL,
        _pg("pg-p1", role=NodeRole.PRIMARY, is_alive=False),
        [_pg("pg-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=25.0)],
        FailoverRecommendation.BLOCKED_REPLICA_LAG_EXCEEDED,
    ),
    BenchmarkScenario(
        "az-async-rpo-block",
        "Primary down with only ASYNCHRONOUS replica blocks promotion to avoid data loss",
        DatabaseEngineType.AZURE_SQL,
        _az("az-p1", role=NodeRole.PRIMARY, is_alive=False),
        [_az("az-r1", role=NodeRole.REPLICA, is_alive=True, sync_state=SyncState.ASYNCHRONOUS, replication_lag_seconds=0.1)],
        FailoverRecommendation.BLOCKED_REPLICA_LAG_EXCEEDED,
    ),
    BenchmarkScenario(
        "pg-tie-break-cache-hit",
        "Equal replication lag promotes replica with higher cache hit ratio",
        DatabaseEngineType.POSTGRESQL,
        _pg("pg-p1", role=NodeRole.PRIMARY, is_alive=False),
        [
            _pg("pg-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=0.5, cache_hit_ratio_pct=91.0),
            _pg("pg-r2", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=0.5, cache_hit_ratio_pct=99.4),
        ],
        FailoverRecommendation.PROMOTE_REPLICA,
        expected_target="pg-r2",
    ),
    BenchmarkScenario(
        "mssql-strict-quorum-block",
        "Strict policy requiring 2 healthy replicas blocks when only 1 replica is alive",
        DatabaseEngineType.SQL_SERVER,
        _mssql("ms-p1", role=NodeRole.PRIMARY, is_alive=False),
        [_mssql("ms-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=0.2)],
        FailoverRecommendation.BLOCKED_INSUFFICIENT_QUORUM,
        policy=FailoverPolicy(min_healthy_replicas=2),
    ),
    BenchmarkScenario(
        "pg-boundary-exact-lag-ok",
        "Replica at exact max_replication_lag_seconds boundary is eligible for promotion",
        DatabaseEngineType.POSTGRESQL,
        _pg("pg-p1", role=NodeRole.PRIMARY, is_alive=False),
        [_pg("pg-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED, replication_lag_seconds=5.0)],
        FailoverRecommendation.PROMOTE_REPLICA,
        expected_target="pg-r1",
        policy=FailoverPolicy(max_replication_lag_seconds=5.0),
    ),
    BenchmarkScenario(
        "az-mixed-healthy-steady",
        "Azure SQL primary below 80% connection limit remains steady state",
        DatabaseEngineType.AZURE_SQL,
        _az("az-p1", role=NodeRole.PRIMARY, is_alive=True, connection_utilization_pct=79.9),
        [_az("az-r1", role=NodeRole.STANDBY, is_alive=True, sync_state=SyncState.SYNCHRONIZED)],
        FailoverRecommendation.NONE_STEADY_STATE,
        policy=FailoverPolicy(max_connection_utilization_pct=80.0),
    ),
]


def evaluate_naive_baseline(scenario: BenchmarkScenario) -> FailoverRecommendation:
    """Naive baseline without SLO/quorum checks: steady if primary alive else promote first live replica."""
    if scenario.primary is not None and scenario.primary.is_alive:
        return FailoverRecommendation.NONE_STEADY_STATE
    if any(r.is_alive for r in scenario.replicas):
        return FailoverRecommendation.PROMOTE_REPLICA
    return FailoverRecommendation.BLOCKED_INSUFFICIENT_QUORUM


def run_failover_benchmark() -> Dict[str, Any]:
    """Run all scenarios comparing naive baseline against FailoverEvaluator with latency stats."""
    rows: List[Dict[str, Any]] = []
    latencies_ms: List[float] = []
    baseline_passed = 0
    sentinel_passed = 0

    for sc in BENCHMARK_SCENARIOS:
        naive_rec = evaluate_naive_baseline(sc)
        naive_ok = naive_rec == sc.expected
        if naive_ok:
            baseline_passed += 1

        evaluator = FailoverEvaluator(sc.policy)
        t0 = time.perf_counter()
        report = evaluator.evaluate_cluster(sc.scenario_id, sc.engine, sc.primary, sc.replicas)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(round(dt_ms, 4))

        target_ok = sc.expected_target is None or report.recommended_target_node_id == sc.expected_target
        sentinel_ok = report.recommendation == sc.expected and target_ok
        if sentinel_ok:
            sentinel_passed += 1

        rows.append(
            {
                "scenario_id": sc.scenario_id,
                "engine": sc.engine.value,
                "expected": sc.expected.value,
                "naive_baseline": naive_rec.value,
                "naive_match": naive_ok,
                "sentinel_decision": report.recommendation.value,
                "sentinel_target": report.recommended_target_node_id,
                "sentinel_match": sentinel_ok,
                "latency_ms": round(dt_ms, 4),
            }
        )

    sorted_lat = sorted(latencies_ms)
    n = len(sorted_lat)
    p50 = sorted_lat[n // 2]
    p95_idx = min(n - 1, max(0, int(0.95 * n)))
    p95 = sorted_lat[p95_idx]

    return {
        "total_cases": n,
        "naive_baseline_passed": baseline_passed,
        "sentinel_passed": sentinel_passed,
        "controls_checked_pct": round((sentinel_passed / n) * 100.0, 2),
        "p50_latency_ms": p50,
        "p95_latency_ms": p95,
        "scenarios": rows,
    }


def write_benchmark_results(
    report: Dict[str, Any], out_dir: Optional[Path] = None
) -> Tuple[Path, Path]:
    """Write benchmark.json and latest.md under results/."""
    target_dir = Path(out_dir) if out_dir else Path("results")
    target_dir.mkdir(parents=True, exist_ok=True)
    json_path = target_dir / "benchmark.json"
    md_path = target_dir / "latest.md"

    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    n = report["total_cases"]
    lines = [
        "# Failover Policy Benchmark Results",
        "",
        "Measured command: `python3 -m bench.run_benchmark`",
        "",
        "| Metric | Naive Baseline | FailoverEvaluator |",
        "| --- | --- | --- |",
        f"| Policy & safety controls passed | {report['naive_baseline_passed']} / {n} | {report['sentinel_passed']} / {n} ({report['controls_checked_pct']}%) |",
        f"| Median evaluation latency (p50) | - | {report['p50_latency_ms']:.4f} ms |",
        f"| p95 evaluation latency | - | {report['p95_latency_ms']:.4f} ms |",
        "",
        "| Scenario | Expected | Naive Baseline | FailoverEvaluator | Latency (ms) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in report["scenarios"]:
        lines.append(
            f"| `{r['scenario_id']}` | `{r['expected']}` | `{r['naive_baseline']}` | `{r['sentinel_decision']}` | {r['latency_ms']:.4f} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return json_path, md_path


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run FailoverEvaluator benchmark suite.")
    parser.add_argument("--out-dir", default="results", help="Directory for benchmark JSON and Markdown outputs.")
    args = parser.parse_args(argv)
    report = run_failover_benchmark()
    write_benchmark_results(report, out_dir=Path(args.out_dir))
    print(json.dumps(report, indent=2))
    return 0 if report["sentinel_passed"] == report["total_cases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
