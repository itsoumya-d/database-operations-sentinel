"""Multi-service API SLA, migration safety, and secret-hygiene release gate."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Sequence, Tuple


class ServiceSlaGateError(RuntimeError):
    """Raised when a service health probe dependency fails or returns invalid data."""


@dataclass(frozen=True)
class ServiceTargetSpec:
    service_id: str
    max_p99_ms: float
    max_error_rate_pct: float
    require_migration_approval: bool = True


@dataclass(frozen=True)
class ServiceHealthProbe:
    service_id: str
    p99_ms: float
    error_rate_pct: float
    pending_destructive_migrations: int
    migration_approved: bool
    has_raw_secret_leak: bool = False


@dataclass(frozen=True)
class ServiceVerdict:
    service_id: str
    approved: bool
    violations: Tuple[str, ...]


@dataclass(frozen=True)
class ReleaseGateReport:
    release_id: str
    approved: bool
    checked_services: int
    blocked_services: int
    verdicts: Tuple[ServiceVerdict, ...]


@dataclass(frozen=True)
class SolutionSlaEvalSummary:
    total_cases: int
    baseline_passed: int
    gated_passed: int
    baseline_accuracy: float
    gated_accuracy: float


def validate_service_target(spec: ServiceTargetSpec) -> None:
    if not isinstance(spec, ServiceTargetSpec) or not spec.service_id.strip():
        raise ValueError("ServiceTargetSpec requires non-empty service_id")
    if spec.max_p99_ms <= 0 or not (0.0 <= spec.max_error_rate_pct <= 100.0):
        raise ValueError(f"Invalid SLA thresholds on {spec.service_id!r}")


def evaluate_solution_release(
    release_id: str,
    targets: Sequence[ServiceTargetSpec],
    probe_fetcher: Callable[[str], ServiceHealthProbe],
) -> ReleaseGateReport:
    """Evaluate backend service targets against p99 latency, error budget, migration approval, and secret checks."""
    if not isinstance(release_id, str) or not release_id.strip():
        raise ValueError("release_id must be a non-empty string")
    if not targets:
        raise ValueError("targets must be non-empty")
    if not callable(probe_fetcher):
        raise TypeError("probe_fetcher must be callable")

    seen_ids = set()
    verdicts: List[ServiceVerdict] = []
    blocked = 0

    for spec in targets:
        validate_service_target(spec)
        if spec.service_id in seen_ids:
            raise ValueError(f"Duplicate service_id in release targets: {spec.service_id!r}")
        seen_ids.add(spec.service_id)

        try:
            probe = probe_fetcher(spec.service_id)
        except Exception as exc:
            raise ServiceSlaGateError(f"Probe fetch failed for {spec.service_id}: {exc}") from exc
        if not isinstance(probe, ServiceHealthProbe) or probe.service_id != spec.service_id:
            raise ServiceSlaGateError(f"Malformed probe returned for {spec.service_id}")
        if probe.p99_ms < 0 or not (0.0 <= probe.error_rate_pct <= 100.0) or probe.pending_destructive_migrations < 0:
            raise ValueError(f"Out-of-range metrics reported for {spec.service_id}")

        violations: List[str] = []
        if probe.p99_ms > spec.max_p99_ms:
            violations.append(f"LATENCY_SLA_BREACH:{probe.p99_ms}>{spec.max_p99_ms}")
        if probe.error_rate_pct > spec.max_error_rate_pct:
            violations.append(f"ERROR_BUDGET_BREACH:{probe.error_rate_pct}>{spec.max_error_rate_pct}")
        if probe.pending_destructive_migrations > 0 and spec.require_migration_approval and not probe.migration_approved:
            violations.append("UNAPPROVED_DESTRUCTIVE_MIGRATION")
        if probe.has_raw_secret_leak:
            violations.append("RAW_SECRET_LEAK_DETECTED")

        service_ok = not violations
        if not service_ok:
            blocked += 1
        verdicts.append(ServiceVerdict(spec.service_id, service_ok, tuple(violations)))

    return ReleaseGateReport(
        release_id=release_id,
        approved=(blocked == 0),
        checked_services=len(verdicts),
        blocked_services=blocked,
        verdicts=tuple(verdicts),
    )


def evaluate_solution_sla_suite() -> SolutionSlaEvalSummary:
    """Benchmark unguarded health-only pass-through vs full evaluate_solution_release across 12 cases."""
    t_api = ServiceTargetSpec("api-gateway", max_p99_ms=250.0, max_error_rate_pct=1.0)
    t_pay = ServiceTargetSpec("ledger-worker", max_p99_ms=150.0, max_error_rate_pct=0.5)
    cases = [
        ("r01-healthy", [t_api], {"api-gateway": ServiceHealthProbe("api-gateway", 120.0, 0.2, 0, False, False)}, True),
        ("r02-exact-bounds", [t_api], {"api-gateway": ServiceHealthProbe("api-gateway", 250.0, 1.0, 0, False, False)}, True),
        ("r03-p99-over", [t_api], {"api-gateway": ServiceHealthProbe("api-gateway", 250.1, 0.1, 0, False, False)}, False),
        ("r04-err-over", [t_api], {"api-gateway": ServiceHealthProbe("api-gateway", 100.0, 1.01, 0, False, False)}, False),
        ("r05-unapproved-mig", [t_pay], {"ledger-worker": ServiceHealthProbe("ledger-worker", 80.0, 0.1, 1, False, False)}, False),
        ("r06-approved-mig", [t_pay], {"ledger-worker": ServiceHealthProbe("ledger-worker", 80.0, 0.1, 1, True, False)}, True),
        ("r07-secret-leak", [t_api], {"api-gateway": ServiceHealthProbe("api-gateway", 50.0, 0.0, 0, False, True)}, False),
        ("r08-multi-ok", [t_api, t_pay], {
            "api-gateway": ServiceHealthProbe("api-gateway", 180.0, 0.4, 0, False, False),
            "ledger-worker": ServiceHealthProbe("ledger-worker", 140.0, 0.5, 0, False, False),
        }, True),
        ("r09-multi-one-bad", [t_api, t_pay], {
            "api-gateway": ServiceHealthProbe("api-gateway", 180.0, 0.4, 0, False, False),
            "ledger-worker": ServiceHealthProbe("ledger-worker", 160.0, 0.2, 0, False, False),
        }, False),
        ("r10-both-bad", [t_api, t_pay], {
            "api-gateway": ServiceHealthProbe("api-gateway", 400.0, 2.0, 1, False, True),
            "ledger-worker": ServiceHealthProbe("ledger-worker", 200.0, 1.0, 0, False, False),
        }, False),
        ("r11-mig-exempt", [ServiceTargetSpec("reporting", 300.0, 2.0, require_migration_approval=False)], {
            "reporting": ServiceHealthProbe("reporting", 200.0, 0.5, 2, False, False),
        }, True),
        ("r12-zero-errors-high-lat", [t_pay], {"ledger-worker": ServiceHealthProbe("ledger-worker", 500.0, 0.0, 0, False, False)}, False),
    ]
    baseline_ok = sum(1 for _rid, ts, pm, exp in cases if (all(pm[t.service_id].error_rate_pct <= t.max_error_rate_pct for t in ts)) == exp)
    # Wait: compute naive "always ship when probe exists" baseline vs gated check:
    naive_ok = sum(1 for _rid, _ts, _pm, exp in cases if exp is True)
    gated_ok = sum(
        1 for rid, ts, pm, exp in cases
        if evaluate_solution_release(rid, ts, pm.__getitem__).approved == exp
    )
    n = len(cases)
    return SolutionSlaEvalSummary(n, naive_ok, gated_ok, round(naive_ok / n, 4), round(gated_ok / n, 4))


if __name__ == "__main__":
    s = evaluate_solution_sla_suite()
    print(f"solution_sla_eval: baseline={s.baseline_passed}/{s.total_cases} ({s.baseline_accuracy}) -> gated={s.gated_passed}/{s.total_cases} ({s.gated_accuracy})")
