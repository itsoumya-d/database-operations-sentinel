"""Isolated signing-cluster and key-custody infrastructure compliance audit."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

_VALID_TIERS = frozenset({"hot", "warm", "cold"})
_REQUIRED_KEYS = (
    "cluster_id",
    "tier",
    "dedicated_node_group",
    "hsm_kms_backed",
    "network_isolated",
    "terraform_managed",
    "terraform_drift_detected",
    "least_privilege_iam",
    "audit_logging_enabled",
    "replicas",
    "signing_quorum_m",
    "signing_quorum_n",
    "key_rotation_days",
)


class CustodyAuditError(ValueError):
    """Raised when a cluster manifest or policy limit is missing or malformed."""


class CustodyDependencyError(RuntimeError):
    """Raised when an injected inventory/policy loader fails or returns bad data."""


@dataclass(frozen=True)
class AuditPolicy:
    """Explicit control thresholds for signing and custody cluster audits."""

    min_hot_replicas: int = 2
    max_key_rotation_days: int = 90
    min_cold_quorum_m: int = 2


@dataclass(frozen=True)
class AuditFinding:
    """Single control evaluation result with remediation guidance."""

    control_id: str
    passed: bool
    message: str
    remediation: str


@dataclass(frozen=True)
class ClusterAuditResult:
    """Aggregate audit decision for one custody cluster."""

    cluster_id: str
    tier: str
    compliant: bool
    passed_controls: int
    failed_controls: int
    total_controls: int
    findings: tuple[AuditFinding, ...]


def _require_bool(raw: Mapping[str, Any], key: str, cid: str) -> bool:
    val = raw.get(key)
    if not isinstance(val, bool):
        raise CustodyAuditError(f"{cid}: field '{key}' must be a boolean")
    return val


def _require_int(raw: Mapping[str, Any], key: str, cid: str) -> int:
    val = raw.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise CustodyAuditError(f"{cid}: field '{key}' must be an integer")
    return val


def audit_custody_cluster(
    cluster: Mapping[str, Any],
    *,
    policy: AuditPolicy = AuditPolicy(),
) -> ClusterAuditResult:
    """Audit one custody/signing cluster manifest against isolation and quorum controls."""
    if not isinstance(cluster, Mapping):
        raise CustodyAuditError("cluster manifest must be a mapping")
    missing = [k for k in _REQUIRED_KEYS if k not in cluster]
    if missing:
        raise CustodyAuditError(f"cluster manifest missing required fields: {', '.join(missing)}")

    cid = str(cluster["cluster_id"]).strip()
    if not cid:
        raise CustodyAuditError("cluster_id must not be empty")
    tier = str(cluster["tier"]).strip().lower()
    if tier not in _VALID_TIERS:
        raise CustodyAuditError(f"{cid}: invalid tier '{tier}'; expected one of {sorted(_VALID_TIERS)}")

    dedicated = _require_bool(cluster, "dedicated_node_group", cid)
    hsm_backed = _require_bool(cluster, "hsm_kms_backed", cid)
    net_isolated = _require_bool(cluster, "network_isolated", cid)
    tf_managed = _require_bool(cluster, "terraform_managed", cid)
    tf_drift = _require_bool(cluster, "terraform_drift_detected", cid)
    least_priv = _require_bool(cluster, "least_privilege_iam", cid)
    audit_log = _require_bool(cluster, "audit_logging_enabled", cid)
    replicas = _require_int(cluster, "replicas", cid)
    quorum_m = _require_int(cluster, "signing_quorum_m", cid)
    quorum_n = _require_int(cluster, "signing_quorum_n", cid)
    rotation_days = _require_int(cluster, "key_rotation_days", cid)

    if replicas < 0 or quorum_m < 1 or quorum_n < quorum_m or rotation_days < 0:
        raise CustodyAuditError(f"{cid}: invalid numeric bounds for replicas, quorum, or key_rotation_days")

    min_reps = policy.min_hot_replicas if tier in {"hot", "warm"} else 1
    min_m = policy.min_cold_quorum_m if tier == "cold" else 1
    checks = (
        ("KEY-ISO-001", dedicated, "Dedicated signing node group required.", "Isolate signing pods on tainted nodes."),
        ("KEY-HSM-001", hsm_backed, "HSM/KMS-backed key storage required.", "Move root/signing keys into KMS or CloudHSM."),
        ("KEY-NET-001", net_isolated, "Private network isolation required.", "Restrict cluster traffic via VPC PrivateLink and deny-all egress."),
        ("KEY-IAC-001", tf_managed and not tf_drift, "Terraform-managed state with zero drift required.", "Bring resources under Terraform and reconcile drift."),
        ("KEY-IAM-001", least_priv, "Least-privilege IAM role required.", "Remove wildcard actions and scope policies to key ARNs."),
        ("KEY-AUD-001", audit_log, "Immutable audit logging required.", "Enable CloudTrail/K8s audit log forwarding."),
        ("KEY-AVL-001", replicas >= min_reps, f"Replica count {replicas} below minimum {min_reps} for tier '{tier}'.", f"Scale replicas to at least {min_reps}."),
        ("KEY-QRM-001", quorum_m >= min_m, f"Signing quorum {quorum_m}/{quorum_n} below minimum m={min_m} for tier '{tier}'.", f"Raise signing quorum threshold m to >= {min_m}."),
        ("KEY-ROT-001", 0 < rotation_days <= policy.max_key_rotation_days, f"Key rotation interval {rotation_days}d exceeds {policy.max_key_rotation_days}d.", f"Set automatic rotation between 1 and {policy.max_key_rotation_days} days."),
    )
    findings = tuple(
        AuditFinding(control_id=ctrl_id, passed=ok, message=("ok" if ok else msg), remediation=("" if ok else fix))
        for ctrl_id, ok, msg, fix in checks
    )
    passed_count = sum(1 for f in findings if f.passed)
    failed_count = len(findings) - passed_count
    return ClusterAuditResult(
        cluster_id=cid,
        tier=tier,
        compliant=(failed_count == 0),
        passed_controls=passed_count,
        failed_controls=failed_count,
        total_controls=len(findings),
        findings=findings,
    )


def audit_custody_fleet(
    clusters: Sequence[Mapping[str, Any]],
    *,
    policy: AuditPolicy = AuditPolicy(),
    inventory_loader: Callable[[], Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Audit a batch of custody clusters and report control conservation totals."""
    if inventory_loader is not None:
        try:
            loaded = inventory_loader()
        except Exception as exc:  # noqa: BLE001
            raise CustodyDependencyError(f"inventory loader failed: {exc}") from exc
        if not isinstance(loaded, Sequence) or isinstance(loaded, (str, bytes)):
            raise CustodyDependencyError("inventory loader must return a sequence of cluster mappings")
        clusters = loaded

    if not clusters:
        raise CustodyAuditError("clusters must not be empty")

    results = [audit_custody_cluster(c, policy=policy) for c in clusters]
    compliant = sum(1 for r in results if r.compliant)
    non_compliant = len(results) - compliant
    return {
        "total_clusters": len(results),
        "compliant": compliant,
        "non_compliant": non_compliant,
        "conservation_ok": (len(results) == compliant + non_compliant)
        and all(r.total_controls == r.passed_controls + r.failed_controls for r in results),
        "results": [asdict(r) for r in results],
    }


def _eval_cases() -> list[tuple[Mapping[str, Any], bool]]:
    base = {
        "cluster_id": "hot-sg-01",
        "tier": "hot",
        "dedicated_node_group": True,
        "hsm_kms_backed": True,
        "network_isolated": True,
        "terraform_managed": True,
        "terraform_drift_detected": False,
        "least_privilege_iam": True,
        "audit_logging_enabled": True,
        "replicas": 3,
        "signing_quorum_m": 2,
        "signing_quorum_n": 3,
        "key_rotation_days": 30,
    }
    return [
        (base, True),
        ({**base, "cluster_id": "cold-sg-01", "tier": "cold", "replicas": 1, "signing_quorum_m": 3, "signing_quorum_n": 5}, True),
        ({**base, "cluster_id": "no-hsm", "hsm_kms_backed": False}, False),
        ({**base, "cluster_id": "tf-drift", "terraform_drift_detected": True}, False),
        ({**base, "cluster_id": "weak-cold-quorum", "tier": "cold", "replicas": 1, "signing_quorum_m": 1, "signing_quorum_n": 3}, False),
        ({**base, "cluster_id": "stale-rotation", "key_rotation_days": 180}, False),
    ]


def evaluate_custody_audit_suite() -> dict[str, Any]:
    """Compare replicas-only baseline against full custody cluster audit on 6 fixed cases."""
    cases = _eval_cases()
    baseline_matched = sum(1 for c, exp in cases if (int(c["replicas"]) >= 1) == exp)
    audited_matched = sum(1 for c, exp in cases if audit_custody_cluster(c).compliant == exp)
    return {
        "total_cases": len(cases),
        "baseline_matched": baseline_matched,
        "audited_matched": audited_matched,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit custody signing clusters for isolation and key controls.")
    parser.add_argument("--eval", action="store_true", help="Run fixed 6-case baseline vs audit evaluation.")
    args = parser.parse_args(argv)
    if args.eval:
        print(json.dumps(evaluate_custody_audit_suite(), indent=2))
        return 0
    print(json.dumps(audit_custody_fleet([c for c, _ in _eval_cases()]), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
