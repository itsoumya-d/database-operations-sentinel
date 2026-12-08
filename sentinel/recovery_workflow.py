"""Durable backup/recovery workflow preflight with human-in-the-loop approval."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class RecoveryWorkflowError(ValueError):
    """Raised when a durable recovery workflow manifest or spec is invalid."""


@dataclass(frozen=True)
class DataStoreRecoveryPlan:
    store_id: str
    engine: str
    backup_uri: str
    checksum_sha256: str
    backup_age_hours: float
    max_rpo_hours: float
    restore_rto_seconds: int
    max_rto_seconds: int
    elastic_max_concurrency: int
    restore_verified: bool


@dataclass(frozen=True)
class DurableWorkflowSpec:
    workflow_id: str
    stores: tuple[DataStoreRecoveryPlan, ...]
    proposed_by_agent: str
    human_approved: bool
    approver: str = ""
    attempt_count: int = 1
    max_attempts: int = 3


@dataclass(frozen=True)
class RecoveryCheckFinding:
    store_id: str
    code: str
    message: str


@dataclass(frozen=True)
class WorkflowRecoveryReport:
    workflow_id: str
    state: str
    ready: bool
    stores_evaluated: int
    checks_total: int
    checks_passed: int
    findings: tuple[RecoveryCheckFinding, ...]
    proposed_by_agent: str
    human_approved: bool
    approver: str
    attempt_count: int
    max_attempts: int
    workflow_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "findings": [asdict(f) for f in self.findings]}


def _require_non_empty(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RecoveryWorkflowError(f"Field '{field_name}' must be a non-empty string.")
    return value.strip()


def _parse_store(raw: object, index: int) -> DataStoreRecoveryPlan:
    if not isinstance(raw, dict):
        raise RecoveryWorkflowError(f"stores[{index}] must be a JSON object.")
    try:
        return DataStoreRecoveryPlan(
            store_id=_require_non_empty(raw.get("store_id"), f"stores[{index}].store_id"),
            engine=_require_non_empty(raw.get("engine"), f"stores[{index}].engine"),
            backup_uri=_require_non_empty(raw.get("backup_uri"), f"stores[{index}].backup_uri"),
            checksum_sha256=str(raw.get("checksum_sha256", "")),
            backup_age_hours=float(raw["backup_age_hours"]),
            max_rpo_hours=float(raw["max_rpo_hours"]),
            restore_rto_seconds=int(raw["restore_rto_seconds"]),
            max_rto_seconds=int(raw["max_rto_seconds"]),
            elastic_max_concurrency=int(raw["elastic_max_concurrency"]),
            restore_verified=bool(raw["restore_verified"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RecoveryWorkflowError(f"Invalid stores[{index}] definition: {exc}") from exc


def load_recovery_manifest(path: Path | str) -> DurableWorkflowSpec:
    """Load and validate a durable recovery workflow JSON manifest."""
    manifest_path = Path(path)
    if not manifest_path.is_file():
        raise RecoveryWorkflowError(f"Manifest file not found: {manifest_path}")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RecoveryWorkflowError(f"Invalid JSON in {manifest_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise RecoveryWorkflowError("Manifest root must be a JSON object.")
    raw_stores = payload.get("stores")
    if not isinstance(raw_stores, list) or not raw_stores:
        raise RecoveryWorkflowError("Manifest 'stores' must be a non-empty list.")
    try:
        attempt_count = int(payload.get("attempt_count", 1))
        max_attempts = int(payload.get("max_attempts", 3))
    except (TypeError, ValueError) as exc:
        raise RecoveryWorkflowError(f"Invalid attempt bounds: {exc}") from exc
    return DurableWorkflowSpec(
        workflow_id=_require_non_empty(payload.get("workflow_id"), "workflow_id"),
        stores=tuple(_parse_store(item, idx) for idx, item in enumerate(raw_stores)),
        proposed_by_agent=_require_non_empty(payload.get("proposed_by_agent"), "proposed_by_agent"),
        human_approved=bool(payload.get("human_approved", False)),
        approver=str(payload.get("approver", "")).strip(),
        attempt_count=attempt_count,
        max_attempts=max_attempts,
    )


def _compute_digest(spec: DurableWorkflowSpec, state: str) -> str:
    payload = {
        "workflow_id": spec.workflow_id, "state": state, "proposed_by_agent": spec.proposed_by_agent,
        "human_approved": spec.human_approved, "approver": spec.approver.strip(),
        "attempt_count": spec.attempt_count, "max_attempts": spec.max_attempts,
        "stores": [asdict(s) for s in spec.stores],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def verify_backup_and_recovery_plan(spec: DurableWorkflowSpec) -> WorkflowRecoveryReport:
    """Verify per-store backups, tested restore drills, retry bounds, and human approval."""
    workflow_id = _require_non_empty(spec.workflow_id, "workflow_id")
    proposed_by_agent = _require_non_empty(spec.proposed_by_agent, "proposed_by_agent")
    if not spec.stores:
        raise RecoveryWorkflowError("Field 'stores' must contain at least one DataStoreRecoveryPlan.")

    findings: list[RecoveryCheckFinding] = []
    technical_failures = 0

    if spec.max_attempts < 1 or not (1 <= spec.attempt_count <= spec.max_attempts):
        technical_failures += 1
        findings.append(RecoveryCheckFinding("workflow", "RETRY_BUDGET_EXHAUSTED",
                                             f"attempt_count={spec.attempt_count} outside 1..{spec.max_attempts}."))

    for s in spec.stores:
        _require_non_empty(s.store_id, "store_id")
        _require_non_empty(s.engine, "engine")
        _require_non_empty(s.backup_uri, "backup_uri")
        if not _SHA256_RE.fullmatch(s.checksum_sha256.strip()):
            technical_failures += 1
            findings.append(RecoveryCheckFinding(s.store_id, "INVALID_CHECKSUM", "Expected 64-hex SHA-256."))
        if s.backup_age_hours < 0 or s.max_rpo_hours <= 0 or s.backup_age_hours > s.max_rpo_hours:
            technical_failures += 1
            findings.append(RecoveryCheckFinding(s.store_id, "RPO_EXCEEDED",
                                                 f"age={s.backup_age_hours}h > max_rpo={s.max_rpo_hours}h."))
        if not s.restore_verified or s.restore_rto_seconds < 0 or s.restore_rto_seconds > s.max_rto_seconds:
            technical_failures += 1
            findings.append(RecoveryCheckFinding(s.store_id, "RESTORE_RTO_FAILED",
                                                 f"verified={s.restore_verified}, rto={s.restore_rto_seconds}s > {s.max_rto_seconds}s."))
        if s.elastic_max_concurrency < 1:
            technical_failures += 1
            findings.append(RecoveryCheckFinding(s.store_id, "ELASTIC_CONCURRENCY_INVALID",
                                                 "elastic_max_concurrency must be >= 1."))

    approver = spec.approver.strip()
    if not (spec.human_approved and approver):
        findings.append(RecoveryCheckFinding("workflow", "HUMAN_APPROVAL_REQUIRED",
                                             "Agent-proposed workflow requires human approval and approver identity."))

    checks_total = 2 + 4 * len(spec.stores)
    state = ("BLOCKED" if technical_failures > 0 else
             "AWAITING_HUMAN_APPROVAL" if not (spec.human_approved and approver) else "VERIFIED_RECOVERABLE")
    return WorkflowRecoveryReport(
        workflow_id=workflow_id, state=state, ready=(state == "VERIFIED_RECOVERABLE"),
        stores_evaluated=len(spec.stores), checks_total=checks_total,
        checks_passed=checks_total - len(findings), findings=tuple(findings),
        proposed_by_agent=proposed_by_agent, human_approved=spec.human_approved, approver=approver,
        attempt_count=spec.attempt_count, max_attempts=spec.max_attempts,
        workflow_digest=_compute_digest(spec, state),
    )


def run_durable_recovery_step(
    spec: DurableWorkflowSpec, ledger_path: Path | str | None = None
) -> WorkflowRecoveryReport:
    """Evaluate recovery readiness and idempotently record the step in a JSONL ledger."""
    report = verify_backup_and_recovery_plan(spec)
    if ledger_path is not None:
        target = Path(ledger_path)
        existing = {str(json.loads(line).get("workflow_digest", ""))
                    for line in target.read_text(encoding="utf-8").splitlines() if line.strip()} if target.is_file() else set()
        if report.workflow_digest not in existing:
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(report.to_dict()) + "\n")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify durable backup/recovery readiness with human approval.")
    parser.add_argument("--manifest", required=True, help="Path to workflow manifest JSON.")
    parser.add_argument("--approve", action="store_true", help="Record explicit human approval for this step.")
    parser.add_argument("--approver", default="", help="Approver identifier required with --approve.")
    parser.add_argument("--ledger", default=None, help="Optional JSONL ledger path for idempotent step logging.")
    args = parser.parse_args(argv)
    try:
        spec = load_recovery_manifest(args.manifest)
        if args.approve:
            spec = replace(spec, human_approved=True, approver=args.approver or spec.approver)
        report = run_durable_recovery_step(spec, ledger_path=args.ledger)
    except RecoveryWorkflowError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report.to_dict(), indent=2))
    return 0 if report.ready else 2


if __name__ == "__main__":
    raise SystemExit(main())
