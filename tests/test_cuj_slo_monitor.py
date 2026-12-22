"""Tests for CUJ/SLI/SLO onboarding, explicit unit validation, and alert-noise triage."""

from __future__ import annotations

import math

import pytest

from sentinel import (
    AlarmEvent,
    CujSloDependencyError,
    CujSloValidationError,
    CujSpec,
    SliSample,
    evaluate_cuj_slo_suite,
    onboard_cuj_monitors,
    triage_alert_stream,
)


def _valid_cuj(cuj_id: str = "checkout-auth") -> CujSpec:
    return CujSpec(
        cuj_id=cuj_id,
        owner_domain="identity",
        sli_target_pct=99.9,
        max_latency_ms=250.0,
        max_ttd_seconds=60.0,
        runbook_url="https://runbooks.internal.example/cuj/checkout-auth",
    )


def _healthy_sample(cuj_id: str = "checkout-auth") -> SliSample:
    return SliSample(
        cuj_id=cuj_id,
        availability_value=99.95,
        availability_unit="pct",
        p95_latency_value=140.0,
        latency_unit="ms",
        detection_delay_value=18.0,
        detection_delay_unit="s",
    )


def test_normal_cuj_onboarding_and_alert_noise_deduplication() -> None:
    report = onboard_cuj_monitors(
        targets=[_valid_cuj("checkout-auth"), _valid_cuj("fleet-ingest")],
        telemetry_fetcher=lambda cid: (
            _healthy_sample(cid)
            if cid == "checkout-auth"
            else SliSample(
                cuj_id=cid,
                availability_value=98.4,
                availability_unit="pct",
                p95_latency_value=420.0,
                latency_unit="ms",
                detection_delay_value=45.0,
                detection_delay_unit="s",
            )
        ),
    )
    assert report.total_cujs == 2
    assert report.healthy_cujs == 1
    assert report.breached_cujs == 1
    assert report.all_healthy is False

    events = [
        AlarmEvent("a-1", "fleet-ingest", "high_latency", "critical", 420.0, "ms", "db pool saturated"),
        AlarmEvent("a-2", "fleet-ingest", "high_latency", "critical", 435.0, "ms", "db pool saturated"),
        AlarmEvent("a-3", "fleet-ingest", "high_latency", "warning", 410.0, "ms", "retry queue elevated"),
        AlarmEvent("a-4", "checkout-auth", "cpu_spike", "warning", 72.0, "pct", "brief spike"),
    ]
    triaged = triage_alert_stream(events)
    assert triaged.raw_alerts == 4
    assert triaged.actionable_alerts == 2
    assert triaged.suppressed_noise == 2
    assert triaged.incidents[0].severity == "critical"
    assert triaged.incidents[0].occurrence_count == 3


def test_empty_inputs_refused_with_clear_error() -> None:
    with pytest.raises(CujSloValidationError) as e1:
        onboard_cuj_monitors([], telemetry_fetcher=_healthy_sample)
    assert e1.value.code == "EMPTY_INPUT"

    with pytest.raises(CujSloValidationError) as e2:
        triage_alert_stream([])
    assert e2.value.code == "EMPTY_INPUT"

    with pytest.raises(CujSloValidationError) as e3:
        CujSpec("", "identity", 99.9, 250.0, 60.0, "https://runbooks.internal.example/r1")
    assert e3.value.code == "EMPTY_INPUT"


def test_unitless_and_malformed_inputs_refused() -> None:
    unitless = SliSample("checkout-auth", 99.95, "", 120.0, "ms", 10.0, "s")
    with pytest.raises(CujSloValidationError) as e_unit:
        onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=lambda _: unitless)
    assert e_unit.value.code == "UNIT_MISSING"

    bad_unit = SliSample("checkout-auth", 99.95, "pct", 120.0, "minutes", 10.0, "s")
    with pytest.raises(CujSloValidationError) as e_bad:
        onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=lambda _: bad_unit)
    assert e_bad.value.code == "INVALID_UNIT"

    nan_sample = SliSample("checkout-auth", math.nan, "pct", 120.0, "ms", 10.0, "s")
    with pytest.raises(CujSloValidationError) as e_nan:
        onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=lambda _: nan_sample)
    assert e_nan.value.code == "MALFORMED_INPUT"

    with pytest.raises(CujSloValidationError) as e_url:
        CujSpec("checkout-auth", "identity", 99.9, 250.0, 60.0, "http://insecure.local/runbook")
    assert e_url.value.code == "MALFORMED_INPUT"


def test_boundary_values_for_slo_target_and_ttd_budget() -> None:
    exact = SliSample("checkout-auth", 99.9, "pct", 250.0, "ms", 60.0, "s")
    rep_ok = onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=lambda _: exact)
    assert rep_ok.all_healthy is True

    just_over = SliSample("checkout-auth", 99.89, "pct", 250.1, "ms", 60.1, "s")
    rep_bad = onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=lambda _: just_over)
    assert rep_bad.all_healthy is False
    assert set(rep_bad.statuses[0].breaches) == {"SLO_AVAILABILITY_BREACH", "LATENCY_SLI_BREACH", "TTD_BUDGET_BREACH"}


def test_dependency_probe_failure_raises_clear_error() -> None:
    def boom(_: str) -> SliSample:
        raise TimeoutError("prometheus query timed out after 5s")

    with pytest.raises(CujSloDependencyError) as exc:
        onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=boom)
    assert "prometheus query timed out" in str(exc.value)

    with pytest.raises(CujSloDependencyError):
        onboard_cuj_monitors([_valid_cuj()], telemetry_fetcher=lambda _: "bad-payload")  # type: ignore[arg-type,return-value]


def test_property_invariants_and_12_bad_inputs_eval_suite() -> None:
    summary = evaluate_cuj_slo_suite()
    assert summary["total_bad_inputs"] == 12
    assert summary["baseline_refused"] == 0
    assert summary["guarded_refused"] == 12

    events = [
        AlarmEvent("e-1", "checkout-auth", "5xx", "critical", 4.2, "pct", "upstream timeout"),
        AlarmEvent("e-2", "checkout-auth", "5xx", "warning", 2.1, "pct", "upstream timeout"),
        AlarmEvent("e-3", "fleet-ingest", "lag", "warning", 800.0, "ms", "replica behind"),
    ]
    res = triage_alert_stream(events)
    assert 1 <= res.actionable_alerts <= res.raw_alerts
    assert res.actionable_alerts + res.suppressed_noise == res.raw_alerts
