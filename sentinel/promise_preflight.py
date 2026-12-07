"""Declarative platform database promise contract & readiness preflight checks."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .config import FailoverPolicy
from .country_pack import CountryPackError, load_country_pack

VALID_ENGINES = frozenset({"postgresql", "mssql"})
VALID_ENVIRONMENTS = frozenset({"dev", "staging", "prod"})
SECRET_KEY_RE = re.compile(r"(password|secret|token|api_key|private_key|connection_string)", re.I)
SECRET_VAL_RE = re.compile(r"(sk_live_|sk_test_|ghp_|AIza[0-9A-Za-z_-]{10,}|-----BEGIN )", re.I)


class PromisePreflightError(ValueError):
    """Raised when a promise request or manifest file is missing, empty, or malformed."""


@dataclass(frozen=True)
class PromiseRequest:
    """Declarative request contract for provisioning a database service instance."""

    promise_id: str
    engine: str
    environment: str
    country: str
    region: str
    storage_gb: int
    ha_replicas: int
    max_rpo_seconds: float
    tls_enabled: bool
    encryption_at_rest: bool
    fencing_enabled: bool
    labels: Dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PreflightFinding:
    """Actionable failure reason and remediation hint for a blocked preflight control."""

    control_id: str
    reason: str
    remediation: str


@dataclass(frozen=True)
class PreflightResult:
    """Deterministic preflight summary with CI exit code and redacted report serialization."""

    promise_id: str
    ready: bool
    exit_code: int
    checks_total: int
    checks_passed: int
    findings: Tuple[PreflightFinding, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "promise_id": self.promise_id,
            "ready": self.ready,
            "exit_code": self.exit_code,
            "checks_total": self.checks_total,
            "checks_passed": self.checks_passed,
            "findings": [
                {"control_id": f.control_id, "reason": f.reason, "remediation": f.remediation}
                for f in self.findings
            ],
        }


def validate_promise_request(req: PromiseRequest) -> None:
    if not isinstance(req.promise_id, str) or not req.promise_id.strip():
        raise PromisePreflightError("promise_id must be a non-empty string")
    if req.engine.lower() not in VALID_ENGINES:
        raise PromisePreflightError(f"Unsupported engine '{req.engine}'. Expected one of: {sorted(VALID_ENGINES)}")
    if req.environment.lower() not in VALID_ENVIRONMENTS:
        raise PromisePreflightError(
            f"Unsupported environment '{req.environment}'. Expected one of: {sorted(VALID_ENVIRONMENTS)}"
        )
    if not isinstance(req.region, str) or not req.region.strip():
        raise PromisePreflightError("region must be a non-empty cloud region")
    if isinstance(req.storage_gb, bool) or not isinstance(req.storage_gb, int) or req.storage_gb < 0:
        raise PromisePreflightError("storage_gb must be a non-negative integer")
    if isinstance(req.ha_replicas, bool) or not isinstance(req.ha_replicas, int) or req.ha_replicas < 0:
        raise PromisePreflightError("ha_replicas must be a non-negative integer")
    if isinstance(req.max_rpo_seconds, bool) or not isinstance(req.max_rpo_seconds, (int, float)) or req.max_rpo_seconds < 0:
        raise PromisePreflightError("max_rpo_seconds must be non-negative")


def load_promise_manifest(path: Path) -> PromiseRequest:
    target = Path(path)
    if not target.is_file():
        raise PromisePreflightError(f"Promise manifest not found: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PromisePreflightError(f"Malformed JSON in promise manifest {target}: {exc}") from exc
    if not isinstance(raw, dict):
        raise PromisePreflightError("Promise manifest must be a JSON object")
    req = PromiseRequest(
        promise_id=str(raw.get("promise_id", "")),
        engine=str(raw.get("engine", "")),
        environment=str(raw.get("environment", "")),
        country=str(raw.get("country", "default")),
        region=str(raw.get("region", "")),
        storage_gb=raw.get("storage_gb", -1),
        ha_replicas=raw.get("ha_replicas", -1),
        max_rpo_seconds=raw.get("max_rpo_seconds", -1.0),
        tls_enabled=bool(raw.get("tls_enabled", False)),
        encryption_at_rest=bool(raw.get("encryption_at_rest", False)),
        fencing_enabled=bool(raw.get("fencing_enabled", False)),
        labels={str(k): str(v) for k, v in (raw.get("labels") or {}).items()},
    )
    validate_promise_request(req)
    return req


def evaluate_promise_preflight(
    req: PromiseRequest,
    policy: Optional[FailoverPolicy] = None,
) -> PreflightResult:
    """Evaluate 6 deterministic provisioning readiness controls before cluster execution."""
    validate_promise_request(req)
    findings: List[PreflightFinding] = []
    country_code = req.country.strip().lower()
    active_policy: Optional[FailoverPolicy] = policy

    try:
        load_country_pack(country_code)
        if active_policy is None:
            active_policy = FailoverPolicy.from_country(country_code)
        if country_code in ("gb", "de") and not req.region.lower().startswith(("eu-", "uk-")):
            findings.append(
                PreflightFinding(
                    "country_pack_governance",
                    f"Region '{req.region}' sits outside EU/UK residency bounds for pack '{country_code}'.",
                    "Select an eu-* or uk-* region before provisioning.",
                )
            )
    except CountryPackError as exc:
        findings.append(
            PreflightFinding(
                "country_pack_governance",
                str(exc),
                "Specify a supported country pack ('default', 'nz', 'gb', 'de').",
            )
        )
        if active_policy is None:
            active_policy = FailoverPolicy()

    if req.storage_gb < 10:
        findings.append(
            PreflightFinding(
                "storage_minimum",
                f"storage_gb={req.storage_gb} is below minimum 10 GB.",
                "Increase storage_gb to at least 10 GB.",
            )
        )

    env = req.environment.lower()
    if env == "prod" and (req.ha_replicas < active_policy.min_healthy_replicas or not req.fencing_enabled):
        findings.append(
            PreflightFinding(
                "prod_ha_quorum",
                f"prod requires ha_replicas >= {active_policy.min_healthy_replicas} and fencing_enabled=True.",
                "Set ha_replicas >= 1 and enable fencing_enabled before production failover.",
            )
        )

    if req.max_rpo_seconds > active_policy.max_replication_lag_seconds:
        findings.append(
            PreflightFinding(
                "rpo_lag_bound",
                f"max_rpo_seconds={req.max_rpo_seconds}s exceeds pack bound {active_policy.max_replication_lag_seconds}s.",
                "Lower max_rpo_seconds within the policy replication lag ceiling.",
            )
        )

    if env == "prod" and (not req.tls_enabled or not req.encryption_at_rest):
        findings.append(
            PreflightFinding(
                "transport_and_storage_encryption",
                "prod workloads require both tls_enabled=True and encryption_at_rest=True.",
                "Enable TLS in transit and encryption at rest.",
            )
        )

    flagged_keys = [
        k for k, v in req.labels.items() if SECRET_KEY_RE.search(k) or SECRET_VAL_RE.search(v)
    ]
    if flagged_keys:
        findings.append(
            PreflightFinding(
                "secret_hygiene",
                f"Inline secret detected in labels key(s) {flagged_keys}: [REDACTED].",
                "Remove credentials from manifest labels and bind via external secret manager.",
            )
        )

    total = 6
    passed = total - len(findings)
    ready = len(findings) == 0
    return PreflightResult(
        promise_id=req.promise_id,
        ready=ready,
        exit_code=0 if ready else 2,
        checks_total=total,
        checks_passed=passed,
        findings=tuple(findings),
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Verify database promise manifest readiness.")
    parser.add_argument("--manifest", required=True, help="Path to JSON promise manifest file")
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        req = load_promise_manifest(Path(args.manifest))
        result = evaluate_promise_preflight(req)
        print(json.dumps(result.to_dict(), indent=2))
        return result.exit_code
    except PromisePreflightError as exc:
        print(json.dumps({"error": str(exc), "exit_code": 1}, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
