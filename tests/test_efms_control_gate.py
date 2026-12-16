import math
import pytest

from sentinel import (
    ControlLoopPolicy,
    EfmsControlError,
    EfmsControllerMonitor,
    SensorPointReading,
    evaluate_efms_suite,
)


class _FailingProbe:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def poll_point(self, point_id: str, timeout_ms: int = 1000) -> SensorPointReading:
        raise self._exc


def test_efms_normal_telemetry_and_bounded_history_ring_buffer() -> None:
    policy = ControlLoopPolicy(
        max_staleness_seconds=10.0,
        max_coolant_temp_c=42.0,
        min_flow_lpm=20.0,
        max_pdu_load_pct=85.0,
        max_history=3,
    )
    mon = EfmsControllerMonitor(policy)
    readings = [
        SensorPointReading("pdu-rack-01", "power", 64.0, age_seconds=2.0, alive=True),
        SensorPointReading("loop-cd-01", "coolant_temp_c", 31.5, age_seconds=1.0, alive=True),
        SensorPointReading("loop-cd-01-flow", "flow_lpm", 34.0, age_seconds=1.0, alive=True),
        SensorPointReading("hvac-crac-01", "air_temp_c", 22.0, age_seconds=3.0, alive=True),
    ]
    report = mon.evaluate_batch(readings)
    assert report.healthy is True
    assert report.alerts == []
    assert report.control_actions == []
    assert len(mon.history("pdu-rack-01")) <= 3
    assert len(mon.all_history()) == 3  # Global history queue stays bounded at max_history


def test_efms_empty_input_rejected() -> None:
    mon = EfmsControllerMonitor()
    with pytest.raises(EfmsControlError, match="at least one"):
        mon.evaluate_batch([])


def test_efms_malformed_and_garbage_readings_flagged_safely() -> None:
    mon = EfmsControllerMonitor()
    report = mon.evaluate_batch([
        SensorPointReading("loop-nan", "coolant_temp_c", math.nan, age_seconds=1.0, alive=True),
        SensorPointReading("pwr-neg", "power", -5.0, age_seconds=1.0, alive=True),
    ])
    assert report.healthy is False
    codes = {a.code for a in report.alerts}
    assert codes == {"GARBAGE_READING"}
    assert all(a.remediation for a in report.alerts)


def test_efms_boundary_silent_late_and_cooling_control_actions() -> None:
    mon = EfmsControllerMonitor(
        ControlLoopPolicy(max_staleness_seconds=5.0, max_coolant_temp_c=40.0, min_flow_lpm=15.0)
    )
    ok_boundary = mon.evaluate_batch([
        SensorPointReading("loop-1", "coolant_temp_c", 40.0, age_seconds=5.0, alive=True),
    ])
    assert ok_boundary.healthy is True

    fault = mon.evaluate_batch([
        SensorPointReading("loop-hot", "coolant_temp_c", 40.1, age_seconds=2.0, alive=True),
        SensorPointReading("loop-late", "flow_lpm", 14.9, age_seconds=5.1, alive=True),
        SensorPointReading("pdu-silent", "power", 0.0, age_seconds=1.0, alive=False),
    ])
    assert fault.healthy is False
    codes = {a.code for a in fault.alerts}
    assert {"HIGH_COOLANT_TEMP", "LOW_FLOW_RATE", "STALE_TELEMETRY", "DEVICE_SILENT"} <= codes
    assert any(act.action == "increase_pump_and_valve_flow" for act in fault.control_actions)


def test_efms_controller_probe_failure_and_timeout() -> None:
    mon = EfmsControllerMonitor()
    with pytest.raises(TimeoutError, match="Modbus"):
        mon.poll_and_evaluate(_FailingProbe(TimeoutError("Modbus TCP poll timed out")), ["loop-1"])
    with pytest.raises(EfmsControlError, match="CAN frame"):
        mon.poll_and_evaluate(_FailingProbe(EfmsControlError("CAN frame CRC mismatch")), ["loop-2"])


def test_efms_failure_cases_benchmark_and_history_invariant() -> None:
    mon = EfmsControllerMonitor(ControlLoopPolicy(max_history=5))
    for i in range(40):
        mon.evaluate_batch([SensorPointReading(f"pt-{i}", "power", 50.0, age_seconds=1.0, alive=True)])
    assert len(mon.all_history()) <= 5

    summary = evaluate_efms_suite()
    assert summary.baseline_handled == 0
    assert summary.guarded_handled == summary.total_failure_cases == 6
    assert summary.history_bounded is True
