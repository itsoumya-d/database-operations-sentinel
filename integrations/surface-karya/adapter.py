"""Public-contract adapter gating database failover proposals with surface-karya verification output."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sentinel.config import FailoverPolicy
from sentinel.engine import (
    DatabaseEngineType,
    NodeRole,
    NodeTelemetry,
    SyncState,
)
from sentinel.evaluator import FailoverEvaluator


class SurfaceKaryaAdapterError(RuntimeError):
    """Raised when surface-karya CLI output or fixture payloads violate the expected contract."""


def _validate_verification(verification: Any, index: int) -> Dict[str, Any]:
    if not isinstance(verification, dict):
        raise SurfaceKaryaAdapterError(f"Record {index} is missing object field 'verification'.")
    passed = verification.get("passed")
    if not isinstance(passed, bool):
        raise SurfaceKaryaAdapterError(f"Record {index} verification.passed must be a boolean.")
    score = verification.get("score")
    if not isinstance(score, (int, float)) or isinstance(score, bool) or not (0 <= score <= 100):
        raise SurfaceKaryaAdapterError(f"Record {index} verification.score must be between 0 and 100.")
    violations = verification.get("violations", [])
    if not isinstance(violations, list) or not all(isinstance(v, str) for v in violations):
        raise SurfaceKaryaAdapterError(f"Record {index} verification.violations must be a list of strings.")
    return {"passed": passed, "score": float(score), "violations": violations}


def _to_node(raw: Dict[str, Any]) -> NodeTelemetry:
    return NodeTelemetry(
        node_id=str(raw["node_id"]),
        engine=DatabaseEngineType(str(raw.get("engine", "postgresql"))),
        role=NodeRole(str(raw["role"])),
        is_alive=bool(raw.get("is_alive", True)),
        sync_state=SyncState(str(raw.get("sync_state", "synchronized"))),
        replication_lag_seconds=float(raw.get("replication_lag_seconds", 0.0)),
        connection_utilization_pct=float(raw.get("connection_utilization_pct", 0.0)),
        transaction_log_used_pct=float(raw.get("transaction_log_used_pct", 0.0)),
        deadlocks_last_interval=int(raw.get("deadlocks_last_interval", 0)),
    )


def verify_via_cli(
    command: Sequence[str],
    input_file: str,
    *,
    timeout_seconds: float = 10.0,
) -> Dict[str, Any]:
    """Invoke external surface-karya CLI (`verify`) and parse its public JSON stdout."""
    if not command:
        raise SurfaceKaryaAdapterError("CLI command must not be empty.")
    if timeout_seconds <= 0:
        raise SurfaceKaryaAdapterError("timeout_seconds must be positive.")

    full_cmd = [*command, input_file]
    try:
        proc = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SurfaceKaryaAdapterError(f"Failed to execute surface-karya CLI: {exc}") from exc

    if proc.returncode not in (0, 1):
        detail = proc.stderr.strip() or f"exit code {proc.returncode}"
        raise SurfaceKaryaAdapterError(f"surface-karya CLI failed: {detail}")

    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SurfaceKaryaAdapterError(f"surface-karya CLI returned invalid JSON: {exc}") from exc
    return _validate_verification(parsed, 0)


def evaluate_verified_proposals(
    records: Sequence[Dict[str, Any]],
    *,
    policy: Optional[FailoverPolicy] = None,
) -> List[Dict[str, Any]]:
    """Block unverified agent payloads; evaluate verified proposals via FailoverEvaluator."""
    if not records:
        raise SurfaceKaryaAdapterError("records must contain at least one proposal.")

    evaluator = FailoverEvaluator(policy or FailoverPolicy())
    results: List[Dict[str, Any]] = []

    for index, record in enumerate(records):
        if not isinstance(record, dict):
            raise SurfaceKaryaAdapterError(f"Record {index} must be a JSON object.")
        cluster_id = str(record.get("cluster_id", "")).strip()
        if not cluster_id:
            raise SurfaceKaryaAdapterError(f"Record {index} requires non-empty 'cluster_id'.")

        verification = _validate_verification(record.get("verification"), index)
        if not verification["passed"]:
            results.append({
                "cluster_id": cluster_id,
                "verified": False,
                "score": verification["score"],
                "recommendation": "BLOCKED_UNVERIFIED_AGENT_PAYLOAD",
                "recommended_target_node_id": None,
                "violations": verification["violations"],
            })
            continue

        engine = DatabaseEngineType(str(record.get("engine", "postgresql")))
        primary = _to_node(record["primary"]) if record.get("primary") is not None else None
        replicas = [_to_node(r) for r in record.get("replicas", [])]
        report = evaluator.evaluate_cluster(cluster_id, engine, primary, replicas)
        results.append({
            "cluster_id": cluster_id,
            "verified": True,
            "score": verification["score"],
            "recommendation": report.recommendation.value,
            "recommended_target_node_id": report.recommended_target_node_id,
            "violations": [],
        })

    return results


def summarize(results: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    blocked = sum(1 for r in results if not r["verified"])
    return {
        "proposals_in": len(results),
        "evaluated": len(results) - blocked,
        "blocked_unverified": blocked,
        "results": list(results),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Gate database failover proposals with surface-karya verification output."
    )
    parser.add_argument("--fixture", required=True, help="Path to fixture JSON file.")
    args = parser.parse_args(argv)

    try:
        path = Path(args.fixture)
        if not path.is_file():
            raise SurfaceKaryaAdapterError(f"Fixture file not found: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        records = payload.get("proposals", [])
        summary = summarize(evaluate_verified_proposals(records))
    except (SurfaceKaryaAdapterError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
