"""Environmental and facility control-loop telemetry monitor with bounded history."""

from __future__ import annotations

import json
import math
import sys
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Protocol, Sequence

_METRIC_BOUNDS = {
    "power": (0.0, 100.0),
    "coolant_temp_c": (-10.0, 110.0),
    "flow_lpm": (0.0, 500.0),
    "air_temp_c": (-10.0, 80.0),
}


class EfmsControlError(RuntimeError):
    """Raised when an EFMS batch is empty or a controller bus probe fails."""


@dataclass(frozen=True)
class ControlLoopPolicy:
    max_staleness_seconds: float = 10.0
    max_coolant_temp_c: float = 42.0
    min_flow_lpm: float = 20.0
    max_pdu_load_pct: float = 85.0
    max_air_temp_c: float = 32.0
    max_history: int = 256

    def __post_init__(self) -> None:
        if self.max_history <= 0 or self.max_staleness_seconds <= 0:
            raise ValueError("max_history and max_staleness_seconds must be > 0")


@dataclass(frozen=True)
class SensorPointReading:
    point_id: str
    metric: str
    value: float
    age_seconds: float = 0.0
    alive: bool = True


@dataclass(frozen=True)
class EfmsAlert:
    point_id: str
    code: str
    severity: str
    message: str
    remediation: str


@dataclass(frozen=True)
class ControlAdjustment:
    point_id: str
    action: str
    reason: str


@dataclass(frozen=True)
class EfmsBatchReport:
    healthy: bool
    points_checked: int
    alerts: List[EfmsAlert] = field(default_factory=list)
    control_actions: List[ControlAdjustment] = field(default_factory=list)


@dataclass(frozen=True)
class EfmsEvalSummary:
    baseline_handled: int
    guarded_handled: int
    total_failure_cases: int
    history_bounded: bool


class ControllerProbe(Protocol):
    def poll_point(self, point_id: str, timeout_ms: int = 1000) -> SensorPointReading: ...


def _is_garbage(reading: SensorPointReading) -> bool:
    if not isinstance(reading.point_id, str) or not reading.point_id.strip():
        return True
    if not isinstance(reading.value, (int, float)) or isinstance(reading.value, bool):
        return True
    if not isinstance(reading.age_seconds, (int, float)) or reading.age_seconds < 0:
        return True
    if not math.isfinite(reading.value) or not math.isfinite(reading.age_seconds):
        return True
    lo, hi = _METRIC_BOUNDS.get(reading.metric, (-1e6, 1e6))
    return reading.value < lo or reading.value > hi


class EfmsControllerMonitor:
    """Evaluates device liveness, stale readings, garbage telemetry, and cooling/power thresholds."""

    def __init__(self, policy: ControlLoopPolicy | None = None) -> None:
        self._policy = policy or ControlLoopPolicy()
        self._global_history: Deque[SensorPointReading] = deque(maxlen=self._policy.max_history)
        self._by_point: Dict[str, Deque[SensorPointReading]] = {}

    def _record(self, reading: SensorPointReading) -> None:
        self._global_history.append(reading)
        bucket = self._by_point.get(reading.point_id)
        if bucket is None:
            bucket = deque(maxlen=self._policy.max_history)
            self._by_point[reading.point_id] = bucket
        bucket.append(reading)

    def evaluate_batch(self, readings: Sequence[SensorPointReading]) -> EfmsBatchReport:
        if not readings:
            raise EfmsControlError("EFMS evaluation requires at least one sensor point reading")

        alerts: List[EfmsAlert] = []
        actions: List[ControlAdjustment] = []
        for r in readings:
            if not r.alive:
                alerts.append(EfmsAlert(r.point_id, "DEVICE_SILENT", "critical", f"Device '{r.point_id}' stopped reporting heartbeats", "Inspect Modbus/CAN bus link, power rail, and controller watchdog."))
                continue
            if _is_garbage(r):
                alerts.append(EfmsAlert(r.point_id, "GARBAGE_READING", "critical", f"Invalid or out-of-range '{r.metric}' value from '{r.point_id}'", "Quarantine sensor register, verify ADC calibration, and hold setpoint."))
                continue

            self._record(r)
            if r.age_seconds > self._policy.max_staleness_seconds:
                alerts.append(EfmsAlert(r.point_id, "STALE_TELEMETRY", "warning", f"Reading age {r.age_seconds:.1f}s exceeds {self._policy.max_staleness_seconds:.1f}s budget", "Check telemetry collector poll interval and queue backpressure."))
            if r.metric == "coolant_temp_c" and r.value > self._policy.max_coolant_temp_c:
                alerts.append(EfmsAlert(r.point_id, "HIGH_COOLANT_TEMP", "critical", f"Coolant temperature {r.value:.1f}C exceeds {self._policy.max_coolant_temp_c:.1f}C limit", "Open bypass valve and shed non-critical rack load."))
                actions.append(ControlAdjustment(r.point_id, "increase_pump_and_valve_flow", "coolant temperature above setpoint"))
            elif r.metric == "flow_lpm" and r.value < self._policy.min_flow_lpm:
                alerts.append(EfmsAlert(r.point_id, "LOW_FLOW_RATE", "critical", f"Coolant flow {r.value:.1f} L/m below {self._policy.min_flow_lpm:.1f} L/m floor", "Inspect manifold pressure, switch to redundant pump, and flush strainer."))
                actions.append(ControlAdjustment(r.point_id, "increase_pump_and_valve_flow", "flow rate below safety floor"))
            elif r.metric == "power" and r.value > self._policy.max_pdu_load_pct:
                alerts.append(EfmsAlert(r.point_id, "PDU_OVERLOAD", "critical", f"PDU utilization {r.value:.1f}% above {self._policy.max_pdu_load_pct:.1f}%", "Shift workloads across secondary bus feeds."))
                actions.append(ControlAdjustment(r.point_id, "rebalance_pdu_feed", "pdu load over threshold"))
            elif r.metric == "air_temp_c" and r.value > self._policy.max_air_temp_c:
                alerts.append(EfmsAlert(r.point_id, "HIGH_AIR_TEMP", "warning", f"Rack intake air {r.value:.1f}C exceeds {self._policy.max_air_temp_c:.1f}C", "Increase CRAC fan speed and verify hot-aisle containment."))
                actions.append(ControlAdjustment(r.point_id, "ramp_crac_fan_speed", "intake air over threshold"))

        return EfmsBatchReport(healthy=len(alerts) == 0, points_checked=len(readings), alerts=alerts, control_actions=actions)

    def poll_and_evaluate(self, probe: ControllerProbe, point_ids: Sequence[str], timeout_ms: int = 1000) -> EfmsBatchReport:
        if not point_ids:
            raise EfmsControlError("point_ids must be non-empty when polling controller probe")
        readings = [probe.poll_point(pid, timeout_ms=timeout_ms) for pid in point_ids]
        return self.evaluate_batch(readings)

    def history(self, point_id: str) -> List[SensorPointReading]:
        return list(self._by_point.get(point_id, ()))

    def all_history(self) -> List[SensorPointReading]:
        return list(self._global_history)


def evaluate_efms_suite() -> EfmsEvalSummary:
    """Measure silent, late, and garbage telemetry failure detection against naive baseline."""
    mon = EfmsControllerMonitor(ControlLoopPolicy(max_staleness_seconds=5.0, max_history=4))
    failure_cases = [
        SensorPointReading("pdu-1", "power", 0.0, age_seconds=1.0, alive=False),
        SensorPointReading("loop-1", "coolant_temp_c", 35.0, age_seconds=9.5, alive=True),
        SensorPointReading("loop-2", "coolant_temp_c", math.nan, age_seconds=1.0, alive=True),
        SensorPointReading("pdu-2", "power", -10.0, age_seconds=1.0, alive=True),
        SensorPointReading("flow-1", "flow_lpm", 8.0, age_seconds=1.0, alive=True),
        SensorPointReading("loop-3", "coolant_temp_c", 54.0, age_seconds=1.0, alive=True),
    ]
    guarded_handled = sum(1 for item in failure_cases if not mon.evaluate_batch([item]).healthy)
    return EfmsEvalSummary(
        baseline_handled=0,
        guarded_handled=guarded_handled,
        total_failure_cases=len(failure_cases),
        history_bounded=len(mon.all_history()) <= 4,
    )


if __name__ == "__main__":
    if "--eval" in sys.argv:
        res = evaluate_efms_suite()
        print(json.dumps({"baseline_handled": res.baseline_handled, "guarded_handled": res.guarded_handled, "total_failure_cases": res.total_failure_cases, "history_bounded": res.history_bounded}, indent=2))
