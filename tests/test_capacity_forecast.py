"""Tests for bounded time-series database capacity and saturation forecasting."""

import math
from pathlib import Path
import pytest

from sentinel.capacity_forecast import (
    CapacityForecastError,
    ForecastPolicy,
    TelemetrySample,
    forecast_cluster_capacity,
    load_forecast_samples,
)


def test_normal_rising_load_predicts_saturation_window() -> None:
    samples = [
        TelemetrySample("pg-prim-1", 0.0, 50.0, 40.0),
        TelemetrySample("pg-prim-1", 3600.0, 60.0, 44.0),
        TelemetrySample("pg-prim-1", 7200.0, 70.0, 48.0),
    ]
    policy = ForecastPolicy(max_connection_pct=85.0, max_wal_pct=90.0, horizon_hours=24.0)
    report = forecast_cluster_capacity("pg-energy-prod", samples, policy=policy, now_seconds=7260.0)
    assert report.risk_level == "CRITICAL"
    assert report.slope_connection_pct_per_hour == pytest.approx(10.0, rel=1e-3)
    assert report.hours_to_saturation == pytest.approx(1.5, rel=1e-2)
    assert report.samples_accepted == 3
    assert "pgbouncer" in report.recommended_action.lower() or "partition" in report.recommended_action.lower()


def test_empty_series_raises_clear_error() -> None:
    with pytest.raises(CapacityForecastError, match="empty"):
        forecast_cluster_capacity("pg-empty", [])
    with pytest.raises(CapacityForecastError, match="cluster_id"):
        forecast_cluster_capacity("  ", [TelemetrySample("pg-1", 10.0, 20.0, 10.0)])


def test_malformed_and_garbage_readings_are_rejected_not_averaged() -> None:
    samples = [
        TelemetrySample("pg-1", 0.0, 40.0, 30.0),
        TelemetrySample("pg-1", 60.0, float("nan"), 30.0),
        TelemetrySample("pg-1", 120.0, 145.0, 30.0),
        TelemetrySample("pg-1", 180.0, -5.0, float("inf")),
        TelemetrySample("pg-1", 240.0, 44.0, 32.0),
    ]
    report = forecast_cluster_capacity("pg-garbage", samples, now_seconds=250.0)
    assert report.rejected_garbage == 3
    assert report.samples_accepted == 2
    assert math.isfinite(report.slope_connection_pct_per_hour)
    assert report.slope_connection_pct_per_hour > 0.0


def test_boundary_exact_threshold_and_bounded_window() -> None:
    # Boundary 1: already at max_connection_pct => hours_to_saturation == 0.0
    at_limit = [
        TelemetrySample("pg-1", 0.0, 80.0, 50.0),
        TelemetrySample("pg-1", 600.0, 85.0, 52.0),
    ]
    rep_limit = forecast_cluster_capacity(
        "pg-limit", at_limit, policy=ForecastPolicy(max_connection_pct=85.0), now_seconds=605.0
    )
    assert rep_limit.hours_to_saturation == 0.0
    assert rep_limit.risk_level == "CRITICAL"

    # Boundary 2: strict max_samples window keeps only the newest max_samples entries
    many = [TelemetrySample("pg-1", float(i * 10), 20.0, 10.0) for i in range(60)]
    rep_bounded = forecast_cluster_capacity(
        "pg-bounded", many, policy=ForecastPolicy(max_samples=10), now_seconds=600.0
    )
    assert rep_bounded.samples_retained == 10


def test_silent_device_gap_and_late_samples_trigger_actionable_alert() -> None:
    samples = [
        TelemetrySample("pg-1", 0.0, 40.0, 20.0),
        TelemetrySample("pg-1", 600.0, None, None),  # silent tick
        TelemetrySample("pg-1", 300.0, 42.0, 21.0),  # late/out-of-order after t=600
        TelemetrySample("pg-1", 660.0, 45.0, 22.0),
    ]
    policy = ForecastPolicy(max_stale_gap_seconds=120.0)
    # Latest valid observation is t=660; now_seconds=1200 => gap 540s > 120s
    report = forecast_cluster_capacity("pg-silent", samples, policy=policy, now_seconds=1200.0)
    assert report.rejected_silent == 1
    assert report.rejected_late == 1
    assert report.silent_gap_alert is True
    assert "heartbeat" in report.recommended_action.lower() or "stale" in report.recommended_action.lower()


def test_missing_or_corrupt_sample_file_raises_capacity_forecast_error(tmp_path: Path) -> None:
    with pytest.raises(CapacityForecastError, match="not found"):
        load_forecast_samples(tmp_path / "missing.json")
    bad = tmp_path / "corrupt.json"
    bad.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(CapacityForecastError, match="Malformed"):
        load_forecast_samples(bad)


def test_invariant_sample_conservation_and_non_negative_eta() -> None:
    samples = [
        TelemetrySample("pg-1", 0.0, 75.0, 40.0),
        TelemetrySample("pg-1", 100.0, None, 40.0),
        TelemetrySample("pg-1", 200.0, 200.0, 40.0),
        TelemetrySample("pg-1", 50.0, 74.0, 40.0),
        TelemetrySample("pg-1", 300.0, 72.0, 39.0),
    ]
    report = forecast_cluster_capacity("pg-inv", samples, now_seconds=310.0)
    total = (
        report.samples_accepted
        + report.rejected_silent
        + report.rejected_late
        + report.rejected_garbage
    )
    assert total == len(samples)
    assert report.hours_to_saturation is None or report.hours_to_saturation >= 0.0
    assert report.risk_level == "OK"
