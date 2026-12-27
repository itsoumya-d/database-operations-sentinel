"""Tests for sentinel.control_diagnostics safety envelope and bus evaluation."""

from __future__ import annotations

import json
import math

import pytest

from sentinel.control_diagnostics import (
    ControlDiagnosticsError,
    ControlFrame,
    DiagnosticLimits,
    evaluate_control_bus,
    evaluate_control_diagnostics_suite,
    evaluate_control_frame,
    main,
)


def test_normal_bus_frames_return_ok() -> None:
    frames = [
        ControlFrame("servo-02", 24.0, 3.2, 40.0, 1.0, 25.0),
        ControlFrame("servo-01", 23.8, 2.5, 38.0, 0.8, 30.0),
    ]
    results = evaluate_control_bus(frames)
    assert [r.device_id for r in results] == ["servo-01", "servo-02"]
    assert all(r.state == "OK" and r.safe_to_command and not r.violations for r in results)


def test_empty_frames_rejected() -> None:
    with pytest.raises(ControlDiagnosticsError, match="non-empty"):
        evaluate_control_bus([])


def test_malformed_frame_and_limits_rejected() -> None:
    with pytest.raises(ControlDiagnosticsError, match="non-empty"):
        evaluate_control_frame(ControlFrame("  ", 24.0, 1.0, 30.0, 1.0, 10.0))
    with pytest.raises(ControlDiagnosticsError, match="finite"):
        evaluate_control_frame(ControlFrame("s1", math.nan, 1.0, 30.0, 1.0, 10.0))
    with pytest.raises(ControlDiagnosticsError, match="negative"):
        evaluate_control_frame(ControlFrame("s1", 24.0, -1.0, 30.0, 1.0, 10.0))
    with pytest.raises(ControlDiagnosticsError, match="fault_codes"):
        evaluate_control_frame(ControlFrame("s1", 24.0, 1.0, 30.0, 1.0, 10.0, ("",)))
    with pytest.raises(ControlDiagnosticsError, match="min_voltage_v"):
        evaluate_control_frame(
            ControlFrame("s1", 24.0, 1.0, 30.0, 1.0, 10.0),
            DiagnosticLimits(min_voltage_v=26.0, max_voltage_v=22.0),
        )
    with pytest.raises(ControlDiagnosticsError, match="duplicate"):
        dup = ControlFrame("s1", 24.0, 1.0, 30.0, 1.0, 10.0)
        evaluate_control_bus([dup, dup])


def test_boundary_thresholds_inclusive_safe_and_trip_beyond() -> None:
    edge_ok = evaluate_control_frame(ControlFrame("s1", 21.6, 12.0, 75.0, 5.0, 250.0))
    assert edge_ok.state == "OK" and edge_ok.safe_to_command

    under = evaluate_control_frame(ControlFrame("s1", 21.5, 4.0, 40.0, 1.0, 50.0))
    assert under.state == "FAULT" and not under.safe_to_command

    over_v = evaluate_control_frame(ControlFrame("s1", 26.5, 4.0, 40.0, 1.0, 50.0))
    assert over_v.state == "ESTOP" and not over_v.safe_to_command

    over_t = evaluate_control_frame(ControlFrame("s1", 24.0, 4.0, 75.1, 1.0, 50.0))
    assert over_t.state == "ESTOP" and "OVERTEMP" in over_t.violations[0]

    stale = evaluate_control_frame(ControlFrame("s1", 24.0, 4.0, 40.0, 1.0, 250.1))
    assert stale.state == "ESTOP" and "STALE_HEARTBEAT" in stale.violations[0]


def test_source_loader_failure_raises_clear_error() -> None:
    def broken_bus() -> list[ControlFrame]:
        raise TimeoutError("bus timeout after 250ms")

    with pytest.raises(ControlDiagnosticsError, match="telemetry source failed"):
        evaluate_control_bus([], source_loader=broken_bus)


def test_property_results_sorted_and_faults_never_safe_to_command() -> None:
    a = ControlFrame("z-axis", 24.0, 14.0, 40.0, 1.0, 20.0)
    b = ControlFrame("a-axis", 24.0, 2.0, 40.0, 1.0, 20.0)
    r1 = evaluate_control_bus([a, b])
    r2 = evaluate_control_bus([b, a])
    assert r1 == r2
    assert all((r.state == "OK") == r.safe_to_command for r in r1)


def test_eval_suite_and_cli_exit_zero(capsys: pytest.CaptureFixture[str]) -> None:
    summary = evaluate_control_diagnostics_suite()
    assert summary["total_cases"] == 12
    assert summary["after_correct"] == 12
    assert summary["before_correct"] < summary["after_correct"]

    assert main(["--eval"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["after_correct"] == 12

    with pytest.raises(ControlDiagnosticsError, match="unsupported arguments"):
        main(["--bad-flag"])
