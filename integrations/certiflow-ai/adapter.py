"""Public-contract adapter from database-operations-sentinel into certiflow-ai evidence manifests."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from sentinel.config import FailoverPolicy
from sentinel.engine import ClusterHealthReport, DatabaseEngineType
from sentinel.evaluator import FailoverEvaluator
from sentinel.mssql import MSSQLTelemetryParser

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_BASE_KEYS = ("id", "controlId", "framework", "type", "uploadedAt", "uploadedBy")


class CertiFlowAdapterError(RuntimeError):
    """Raised when sentinel input or a certiflow-ai manifest violates the public contract."""


def _build_policy(raw_policy: Optional[Mapping[str, Any]]) -> FailoverPolicy:
    if not raw_policy:
        return FailoverPolicy()
    return FailoverPolicy(
        max_replication_lag_seconds=float(raw_policy.get("max_replication_lag_seconds", 2.0)),
        max_connection_utilization_pct=float(raw_policy.get("max_connection_utilization_pct", 85.0)),
        max_transaction_log_used_pct=float(raw_policy.get("max_transaction_log_used_pct", 90.0)),
        min_healthy_replicas=int(raw_policy.get("min_healthy_replicas", 1)),
    )


def evaluate_mssql_clusters(
    clusters: Sequence[Mapping[str, Any]],
    policy: Optional[FailoverPolicy] = None,
) -> Tuple[List[Tuple[ClusterHealthReport, str, str]], List[Dict[str, str]]]:
    """Evaluate SQL Server / Azure SQL snapshots with FailoverEvaluator, recording malformed rows."""
    if not isinstance(clusters, Sequence) or isinstance(clusters, (str, bytes)) or len(clusters) == 0:
        raise CertiFlowAdapterError("clusters must be a non-empty list of cluster snapshots.")

    evaluator = FailoverEvaluator(policy or FailoverPolicy())
    results: List[Tuple[ClusterHealthReport, str, str]] = []
    rejected: List[Dict[str, str]] = []

    for index, raw in enumerate(clusters):
        if not isinstance(raw, Mapping):
            rejected.append({"index": str(index), "reason": "cluster entry must be a JSON object"})
            continue
        cluster_id = raw.get("cluster_id")
        if not isinstance(cluster_id, str) or not cluster_id.strip():
            rejected.append({"index": str(index), "reason": "missing non-empty cluster_id"})
            continue
        engine_raw = str(raw.get("engine", DatabaseEngineType.SQL_SERVER.value)).lower()
        try:
            engine = DatabaseEngineType(engine_raw)
        except ValueError:
            rejected.append({"cluster_id": cluster_id, "reason": f"unsupported engine '{engine_raw}'"})
            continue

        primary_raw = raw.get("primary")
        primary = (
            MSSQLTelemetryParser.parse_primary_telemetry(
                str(primary_raw.get("node_id", f"{cluster_id}-primary")),
                dict(primary_raw),
                engine_type=engine,
            )
            if isinstance(primary_raw, Mapping)
            else None
        )
        replicas_raw = raw.get("replicas", [])
        if not isinstance(replicas_raw, list):
            rejected.append({"cluster_id": cluster_id, "reason": "replicas must be a list"})
            continue
        replicas = [
            MSSQLTelemetryParser.parse_replica_telemetry(
                str(row.get("node_id", f"{cluster_id}-r{pos}")),
                dict(row),
                engine_type=engine,
            )
            for pos, row in enumerate(replicas_raw)
            if isinstance(row, Mapping)
        ]

        report = evaluator.evaluate_cluster(
            cluster_id=cluster_id.strip(),
            engine=engine,
            primary=primary,
            replicas=replicas,
        )
        control_id = str(raw.get("control_id", "CC7.2")).strip() or "Unassigned"
        collected_at = str(raw.get("collected_at") or report.timestamp_iso)
        results.append((report, control_id, collected_at))

    return results, rejected


def reports_to_evidence_records(
    evaluated: Sequence[Tuple[ClusterHealthReport, str, str]],
    *,
    framework: str = "SOC 2",
    collected_by: str = "database-operations-sentinel",
) -> List[Dict[str, Any]]:
    """Map evaluated failover reports into certiflow-ai EvidenceManifestBase records."""
    if not framework.strip() or not collected_by.strip():
        raise CertiFlowAdapterError("framework and collected_by must be non-empty strings.")

    records: List[Dict[str, Any]] = []
    for report, control_id, collected_at in evaluated:
        record_id = f"{report.cluster_id}:{collected_at}"
        records.append(
            {
                "id": record_id,
                "controlId": control_id,
                "framework": framework.strip(),
                "type": "ha_failover_evaluation",
                "uploadedAt": collected_at,
                "uploadedBy": collected_by.strip(),
                "clusterId": report.cluster_id,
                "engine": report.engine.value,
                "recommendation": report.recommendation.value,
                "isPrimaryAlive": report.is_primary_alive,
                "isPrimarySaturated": report.is_primary_saturated,
                "recommendedTargetNodeId": report.recommended_target_node_id,
                "rationale": report.rationale,
            }
        )
    records.sort(key=lambda item: (item["uploadedAt"], item["id"]))
    return records


def validate_certiflow_manifest(
    manifest: Mapping[str, Any],
    *,
    expected_count: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate a public certiflow-ai LedgerManifest JSON object without reimplementing hashing."""
    if not isinstance(manifest, Mapping):
        raise CertiFlowAdapterError("certiflow-ai manifest must be a JSON object.")
    if manifest.get("version") != 1:
        raise CertiFlowAdapterError(f"Unsupported manifest version: {manifest.get('version')!r} (expected 1).")
    if manifest.get("algorithm") != "SHA-256":
        raise CertiFlowAdapterError(f"Unsupported manifest algorithm: {manifest.get('algorithm')!r}.")
    root = manifest.get("root")
    if not isinstance(root, str) or not _HEX64.match(root):
        raise CertiFlowAdapterError("Manifest root must be a 64-character lowercase SHA-256 hex digest.")
    records = manifest.get("records")
    if not isinstance(records, list):
        raise CertiFlowAdapterError("Manifest records must be a list.")
    size = manifest.get("size")
    if size != len(records):
        raise CertiFlowAdapterError(f"Manifest size mismatch: size={size!r}, len(records)={len(records)}.")
    if expected_count is not None and size != expected_count:
        raise CertiFlowAdapterError(f"Manifest count mismatch: got {size}, expected {expected_count}.")
    if not isinstance(manifest.get("generatedAt"), str) or not manifest["generatedAt"].strip():
        raise CertiFlowAdapterError("Manifest generatedAt must be a non-empty ISO timestamp string.")

    seen_ids = set()
    for idx, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            raise CertiFlowAdapterError(f"Manifest record {idx} must be a JSON object.")
        rid = rec.get("id")
        if not isinstance(rid, str) or not rid.strip():
            raise CertiFlowAdapterError(f"Manifest record {idx} is missing non-empty id.")
        if rid in seen_ids:
            raise CertiFlowAdapterError(f"Duplicate record id in manifest: {rid}")
        seen_ids.add(rid)
        rec_hash = rec.get("recordHash")
        if not isinstance(rec_hash, str) or not _HEX64.match(rec_hash):
            raise CertiFlowAdapterError(f"Manifest record {rid} has invalid recordHash.")
    return {
        "valid": True,
        "version": 1,
        "algorithm": "SHA-256",
        "root": root,
        "size": size,
    }


def invoke_certiflow_cli(
    records: Sequence[Mapping[str, Any]],
    *,
    cli_command: Sequence[str],
    timeout_seconds: float = 15.0,
) -> Dict[str, Any]:
    """Send EvidenceManifestBase records over JSON stdio to a certiflow-ai CLI command."""
    if not cli_command:
        raise CertiFlowAdapterError("cli_command must contain an executable and arguments.")
    stdin_payload = json.dumps({"records": list(records)})
    try:
        proc = subprocess.run(
            list(cli_command),
            input=stdin_payload,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CertiFlowAdapterError(f"Failed to invoke certiflow-ai CLI: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CertiFlowAdapterError(f"certiflow-ai CLI exited {proc.returncode}: {detail}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise CertiFlowAdapterError(f"certiflow-ai CLI returned invalid JSON: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CertiFlowAdapterError("certiflow-ai CLI must emit a JSON object manifest.")
    return dict(payload)


def run_compliance_export(
    payload: Mapping[str, Any],
    *,
    cli_command: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Run the end-to-end SQL Server failover -> certiflow-ai evidence manifest pipeline."""
    if not isinstance(payload, Mapping):
        raise CertiFlowAdapterError("Input payload must be a JSON object.")
    policy = _build_policy(payload.get("policy"))
    evaluated, rejected = evaluate_mssql_clusters(payload.get("clusters", []), policy=policy)
    evidence_records = reports_to_evidence_records(
        evaluated,
        framework=str(payload.get("framework", "SOC 2")),
        collected_by=str(payload.get("collected_by", "database-operations-sentinel")),
    )

    manifest_check: Optional[Dict[str, Any]] = None
    if cli_command:
        raw_manifest = invoke_certiflow_cli(evidence_records, cli_command=cli_command)
        manifest_check = validate_certiflow_manifest(raw_manifest, expected_count=len(evidence_records))
    elif "sample_manifest" in payload:
        manifest_check = validate_certiflow_manifest(
            payload["sample_manifest"],
            expected_count=len(evidence_records),
        )

    for rec in evidence_records:
        missing = [key for key in _REQUIRED_BASE_KEYS if not rec.get(key)]
        if missing:
            raise CertiFlowAdapterError(f"Evidence record missing required keys: {missing}")

    return {
        "total_clusters": len(payload.get("clusters", [])),
        "exported_count": len(evidence_records),
        "rejected_count": len(rejected),
        "recommendations": {rec["clusterId"]: rec["recommendation"] for rec in evidence_records},
        "rejected": rejected,
        "manifest_verified": bool(manifest_check and manifest_check.get("valid")),
        "manifest_summary": manifest_check,
        "records": evidence_records,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Export sentinel SQL Server / Azure SQL failover evaluations to certiflow-ai evidence JSON."
    )
    parser.add_argument("--fixture", required=True, help="Path to cluster fixture JSON file.")
    parser.add_argument("--cli", nargs="+", help="Optional certiflow-ai CLI command accepting {records} JSON on stdin.")
    args = parser.parse_args(argv)
    try:
        payload = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
        summary = run_compliance_export(payload, cli_command=args.cli)
    except (OSError, json.JSONDecodeError, CertiFlowAdapterError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
