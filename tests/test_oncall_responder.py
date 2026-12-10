"""Unit and property tests for sentinel.oncall_responder."""

import math
import pytest

from sentinel import (
    IncidentAlert,
    OnCallIncidentCoordinator,
    OnCallRotation,
    OncallTriageError,
    TelemetryReading,
    evaluate_responder_suite,
)


def test_normal_healthy_and_saturation_alert_paths() -> None:
    now = 1_700_000_100.0
    coord = OnCallIncidentCoordinator(OnCallRotation("pri-eng", "sec-eng"))
    assert coord.ingest_reading(TelemetryReading("db-1", now - 2.0, 42.0, 0.2, True), now) is None

    sat = coord.ingest_reading(TelemetryReading("db-2", now - 1.0, 96.0, 0.2, True), now)
    assert isinstance(sat, IncidentAlert)
    assert sat.classification == "SATURATION_BREACH"
    assert sat.severity == "SEV1"
    assert sat.escalated is True
    assert "mitigate_saturation db-2" in sat.action_step


def test_empty_and_malformed_inputs_fail_or_quarantine_cleanly() -> None:
    with pytest.raises(OncallTriageError) as exc_empty:
        OnCallRotation("", "sec-eng")
    assert exc_empty.value.code == "EMPTY_INPUT"

    with pytest.raises(OncallTriageError) as exc_bounds:
        OnCallRotation("pri", "sec", silence_timeout_s=10.0, late_threshold_s=20.0)
    assert exc_bounds.value.code == "MALFORMED_INPUT"

    coord = OnCallIncidentCoordinator(OnCallRotation("pri", "sec"))
    now = 1_700_000_100.0
    nan_alert = coord.ingest_reading(TelemetryReading("db-bad", now - 1.0, float("nan"), 0.1, True), now)
    blank_alert = coord.ingest_reading(TelemetryReading("   ", now - 1.0, 10.0, 0.1, True), now)
    assert nan_alert is not None and nan_alert.classification == "GARBAGE_READING"
    assert blank_alert is not None and blank_alert.classification == "GARBAGE_READING"


def test_silent_and_late_boundary_values_switch_at_exact_thresholds() -> None:
    now = 1_700_000_200.0
    coord = OnCallIncidentCoordinator(
        OnCallRotation("pri", "sec", silence_timeout_s=60.0, late_threshold_s=15.0)
    )
    # Exact late_threshold_s=15.0 is healthy; 15.1 is LATE_READING
    assert coord.ingest_reading(TelemetryReading("n1", now - 15.0, 30.0, 0.1, True), now) is None
    late = coord.ingest_reading(TelemetryReading("n2", now - 15.1, 30.0, 0.1, True), now)
    assert late is not None and late.classification == "LATE_READING"

    # Exact silence_timeout_s=60.0 is LATE_READING; 60.1 is SILENT_NODE
    at_silence_edge = coord.ingest_reading(TelemetryReading("n3", now - 60.0, 30.0, 0.1, True), now)
    past_silence = coord.ingest_reading(TelemetryReading("n4", now - 60.1, 30.0, 0.1, True), now)
    assert at_silence_edge is not None and at_silence_edge.classification == "LATE_READING"
    assert past_silence is not None and past_silence.classification == "SILENT_NODE"
    assert past_silence.severity == "SEV1"


def test_notifier_dependency_failure_raises_clear_error() -> None:
    def broken_pager(_: IncidentAlert) -> bool:
        raise TimeoutError("pager webhook timed out")

    now = 1_700_000_100.0
    coord = OnCallIncidentCoordinator(OnCallRotation("pri", "sec"), notifier_fn=broken_pager)
    with pytest.raises(OncallTriageError) as exc:
        coord.ingest_reading(TelemetryReading("db-dead", now - 1.0, 10.0, 0.0, False), now)
    assert exc.value.code == "NOTIFIER_FAILED"
    assert "pager webhook timed out" in str(exc.value)


def test_out_of_order_late_reading_rejected_as_stale() -> None:
    now = 1_700_000_500.0
    coord = OnCallIncidentCoordinator(OnCallRotation("pri", "sec"))
    assert coord.ingest_reading(TelemetryReading("db-seq", now - 2.0, 20.0, 0.1, True), now) is None
    stale = coord.ingest_reading(TelemetryReading("db-seq", now - 5.0, 20.0, 0.1, True), now)
    assert stale is not None and stale.classification == "LATE_READING"
    assert "out-of-order" in stale.action_step


def test_property_bounded_queue_never_exceeds_max_and_suite_hits_12_of_12() -> None:
    now = 1_700_000_500.0
    coord = OnCallIncidentCoordinator(OnCallRotation("pri", "sec", max_queue_size=4))
    for i in range(25):
        coord.ingest_reading(TelemetryReading(f"bad-{i}", now - 90.0, 20.0, 0.1, True), now)
        assert coord.queue_size <= 4
    assert coord.queue_size == 4
    assert coord.dropped_overflow_count == 21

    baseline, guarded = evaluate_responder_suite(now)
    assert baseline == 3
    assert guarded == 12
