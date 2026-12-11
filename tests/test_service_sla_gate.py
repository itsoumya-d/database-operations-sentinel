"""Tests for multi-service SLA, migration approval, and secret-hygiene release gate."""
from __future__ import annotations

import pytest

from sentinel.service_sla_gate import (
    ServiceHealthProbe,
    ServiceSlaGateError,
    ServiceTargetSpec,
    evaluate_solution_release,
    evaluate_solution_sla_suite,
)


def test_approves_healthy_multi_service_release_with_approved_migration() -> None:
    targets = [
        ServiceTargetSpec("api-gateway", max_p99_ms=250.0, max_error_rate_pct=1.0),
        ServiceTargetSpec("orders-db", max_p99_ms=150.0, max_error_rate_pct=0.5),
    ]
    probes = {
        "api-gateway": ServiceHealthProbe("api-gateway", 140.0, 0.2, 0, False, False),
        "orders-db": ServiceHealthProbe("orders-db", 95.0, 0.1, 1, True, False),
    }
    report = evaluate_solution_release("rel-2026-12", targets, probes.__getitem__)
    assert report.approved is True
    assert report.checked_services == 2
    assert report.blocked_services == 0
    assert all(v.approved and not v.violations for v in report.verdicts)


def test_rejects_empty_and_malformed_release_inputs() -> None:
    t = ServiceTargetSpec("svc-1", 200.0, 1.0)
    with pytest.raises(ValueError, match="targets must be non-empty"):
        evaluate_solution_release("rel-1", [], lambda _s: ServiceHealthProbe("svc-1", 10, 0, 0, False))

    with pytest.raises(ValueError, match="non-empty string"):
        evaluate_solution_release("  ", [t], lambda _s: ServiceHealthProbe("svc-1", 10, 0, 0, False))

    with pytest.raises(ValueError, match="Invalid SLA thresholds"):
        evaluate_solution_release("rel-1", [ServiceTargetSpec("svc-1", -5.0, 1.0)], lambda _s: ServiceHealthProbe("svc-1", 10, 0, 0, False))

    with pytest.raises(ValueError, match="Duplicate service_id"):
        evaluate_solution_release("rel-1", [t, t], lambda _s: ServiceHealthProbe("svc-1", 10, 0, 0, False))


def test_enforces_exact_latency_and_error_budget_boundaries() -> None:
    t = ServiceTargetSpec("edge-api", max_p99_ms=200.0, max_error_rate_pct=1.0)
    exact = evaluate_solution_release(
        "rel-exact", [t], lambda _s: ServiceHealthProbe("edge-api", 200.0, 1.0, 0, False, False)
    )
    assert exact.approved is True

    lat_over = evaluate_solution_release(
        "rel-lat", [t], lambda _s: ServiceHealthProbe("edge-api", 200.1, 1.0, 0, False, False)
    )
    assert lat_over.approved is False
    assert "LATENCY_SLA_BREACH:200.1>200.0" in lat_over.verdicts[0].violations

    err_over = evaluate_solution_release(
        "rel-err", [t], lambda _s: ServiceHealthProbe("edge-api", 200.0, 1.01, 0, False, False)
    )
    assert err_over.approved is False
    assert "ERROR_BUDGET_BREACH:1.01>1.0" in err_over.verdicts[0].violations


def test_blocks_unapproved_destructive_migration_and_secret_leaks() -> None:
    t = ServiceTargetSpec("auth-api", max_p99_ms=200.0, max_error_rate_pct=1.0)
    report = evaluate_solution_release(
        "rel-sec",
        [t],
        lambda _s: ServiceHealthProbe("auth-api", 50.0, 0.0, 2, migration_approved=False, has_raw_secret_leak=True),
    )
    assert report.approved is False
    assert report.blocked_services == 1
    assert set(report.verdicts[0].violations) == {"UNAPPROVED_DESTRUCTIVE_MIGRATION", "RAW_SECRET_LEAK_DETECTED"}


def test_fails_loudly_when_probe_fetcher_times_out_or_returns_wrong_service() -> None:
    t = ServiceTargetSpec("billing-api", max_p99_ms=200.0, max_error_rate_pct=1.0)

    def timeout_fetcher(_sid: str) -> ServiceHealthProbe:
        raise TimeoutError("prometheus endpoint timed out")

    with pytest.raises(ServiceSlaGateError, match="prometheus endpoint timed out"):
        evaluate_solution_release("rel-to", [t], timeout_fetcher)

    with pytest.raises(ServiceSlaGateError, match="Malformed probe"):
        evaluate_solution_release(
            "rel-mismatch", [t], lambda _sid: ServiceHealthProbe("wrong-service", 50.0, 0.0, 0, False)
        )


def test_invariant_checked_services_equals_targets_and_blocks_if_any_blocked() -> None:
    targets = [
        ServiceTargetSpec("s1", 100.0, 1.0),
        ServiceTargetSpec("s2", 100.0, 1.0),
        ServiceTargetSpec("s3", 100.0, 1.0),
    ]
    probes = {
        "s1": ServiceHealthProbe("s1", 50.0, 0.1, 0, False),
        "s2": ServiceHealthProbe("s2", 120.0, 0.1, 0, False),
        "s3": ServiceHealthProbe("s3", 50.0, 0.1, 0, False),
    }
    report = evaluate_solution_release("rel-inv", targets, probes.__getitem__)
    assert report.checked_services == len(targets)
    assert report.blocked_services == sum(1 for v in report.verdicts if not v.approved)
    assert report.approved is False


def test_solution_sla_eval_suite_lifts_baseline_to_full_pass() -> None:
    summary = evaluate_solution_sla_suite()
    assert summary.total_cases == 12
    assert summary.baseline_passed == 5
    assert summary.gated_passed == 12
    assert summary.gated_accuracy == 1.0
