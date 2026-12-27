"""Control, power, and diagnostics safety evaluator for electro-mechanical buses.

Validates per-device telemetry frames against voltage, current, thermal,
control-loop jitter, heartbeat staleness, and latched fault thresholds,
returning deterministic fail-closed verdicts (OK, FAULT, or ESTOP).
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass


class ControlDiagnosticsError(ValueError):
    """Raised on malformed telemetry frames, invalid limits, or loader errors."""


@dataclass(frozen=True)
class DiagnosticLimits:
    """Safe operating envelope for one control bus (24 V nominal default)."""

    min_voltage_v: float = 21.6
    max_voltage_v: float = 26.4
    max_current_a: float = 12.0
    max_temp_c: float = 75.0
    max_loop_jitter_ms: float = 5.0
    max_heartbeat_age_ms: float = 250.0


@dataclass(frozen=True)
class ControlFrame:
    """One diagnostic telemetry sample from a managed actuator or controller."""

    device_id: str
    voltage_v: float
    current_a: float
    temp_c: float
    loop_jitter_ms: float
    heartbeat_age_ms: float
    fault_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeviceDiagnosticResult:
    """Safety verdict for one control frame."""

    device_id: str
    state: str  # "OK", "FAULT", or "ESTOP"
    safe_to_command: bool
    violations: tuple[str, ...]


def _check_finite(name: str, value: object, *, allow_negative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ControlDiagnosticsError(f"{name} must be a finite number, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ControlDiagnosticsError(f"{name} must be finite, got {value!r}")
    if not allow_negative and num < 0.0:
        raise ControlDiagnosticsError(f"{name} cannot be negative, got {num}")
    return num


def _validate_limits(limits: DiagnosticLimits) -> None:
    if not isinstance(limits, DiagnosticLimits):
        raise ControlDiagnosticsError(
            f"limits must be DiagnosticLimits, got {type(limits).__name__}"
        )
    lo = _check_finite("min_voltage_v", limits.min_voltage_v)
    hi = _check_finite("max_voltage_v", limits.max_voltage_v)
    if lo >= hi:
        raise ControlDiagnosticsError(
            f"min_voltage_v ({lo}) must be less than max_voltage_v ({hi})"
        )
    _check_finite("max_current_a", limits.max_current_a)
    _check_finite("max_temp_c", limits.max_temp_c, allow_negative=True)
    _check_finite("max_loop_jitter_ms", limits.max_loop_jitter_ms)
    _check_finite("max_heartbeat_age_ms", limits.max_heartbeat_age_ms)


def evaluate_control_frame(
    frame: ControlFrame,
    limits: DiagnosticLimits | None = None,
) -> DeviceDiagnosticResult:
    """Evaluate one device telemetry frame against safety envelopes."""
    if not isinstance(frame, ControlFrame):
        raise ControlDiagnosticsError(
            f"frame must be ControlFrame, got {type(frame).__name__}"
        )
    cfg = limits or DiagnosticLimits()
    _validate_limits(cfg)
    did = frame.device_id.strip() if isinstance(frame.device_id, str) else ""
    if not did:
        raise ControlDiagnosticsError("device_id must be a non-empty string")

    v = _check_finite("voltage_v", frame.voltage_v)
    amps = _check_finite("current_a", frame.current_a)
    temp = _check_finite("temp_c", frame.temp_c, allow_negative=True)
    jitter = _check_finite("loop_jitter_ms", frame.loop_jitter_ms)
    hb = _check_finite("heartbeat_age_ms", frame.heartbeat_age_ms)
    if not isinstance(frame.fault_codes, (tuple, list)) or not all(
        isinstance(c, str) and c.strip() for c in frame.fault_codes
    ):
        raise ControlDiagnosticsError("fault_codes must be a sequence of non-empty strings")

    violations: list[str] = []
    estop = False
    if v < cfg.min_voltage_v:
        violations.append(f"UNDERVOLTAGE:{v}<{cfg.min_voltage_v}")
    if v > cfg.max_voltage_v:
        violations.append(f"OVERVOLTAGE:{v}>{cfg.max_voltage_v}")
        estop = True
    if amps > cfg.max_current_a:
        violations.append(f"OVERCURRENT:{amps}>{cfg.max_current_a}")
        estop = True
    if temp > cfg.max_temp_c:
        violations.append(f"OVERTEMP:{temp}>{cfg.max_temp_c}")
        estop = True
    if jitter > cfg.max_loop_jitter_ms:
        violations.append(f"LOOP_JITTER:{jitter}>{cfg.max_loop_jitter_ms}")
    if hb > cfg.max_heartbeat_age_ms:
        violations.append(f"STALE_HEARTBEAT:{hb}>{cfg.max_heartbeat_age_ms}")
        estop = True
    for code in sorted(set(c.strip() for c in frame.fault_codes)):
        violations.append(f"FAULT_CODE:{code}")

    if estop:
        state = "ESTOP"
    elif violations:
        state = "FAULT"
    else:
        state = "OK"
    return DeviceDiagnosticResult(
        device_id=did,
        state=state,
        safe_to_command=(state == "OK"),
        violations=tuple(violations),
    )


def evaluate_control_bus(
    frames: Sequence[ControlFrame],
    limits: DiagnosticLimits | None = None,
    *,
    source_loader: Callable[[], Sequence[ControlFrame]] | None = None,
) -> list[DeviceDiagnosticResult]:
    """Evaluate a full bus snapshot deterministically, sorted by device_id."""
    loaded = frames
    if source_loader is not None:
        try:
            loaded = source_loader()
        except Exception as exc:
            raise ControlDiagnosticsError(f"telemetry source failed: {exc}") from exc
    if not isinstance(loaded, Sequence) or isinstance(loaded, (str, bytes)) or not loaded:
        raise ControlDiagnosticsError("frames must be a non-empty sequence of ControlFrame")
    seen: set[str] = set()
    results: list[DeviceDiagnosticResult] = []
    for frame in loaded:
        res = evaluate_control_frame(frame, limits)
        if res.device_id in seen:
            raise ControlDiagnosticsError(f"duplicate device_id in bus snapshot: {res.device_id!r}")
        seen.add(res.device_id)
        results.append(res)
    return sorted(results, key=lambda r: r.device_id)


def evaluate_control_diagnostics_suite() -> dict[str, object]:
    """Measure naive fault-code-only baseline vs full envelope gate across 12 cases."""
    start = time.perf_counter()
    cases = [
        (ControlFrame("d1", 24.0, 4.0, 42.0, 1.2, 40.0), True),
        (ControlFrame("d2", 21.6, 12.0, 75.0, 5.0, 250.0), True),
        (ControlFrame("d3", 26.4, 8.0, 60.0, 2.0, 100.0), True),
        (ControlFrame("d4", 24.0, 5.0, 45.0, 1.0, 50.0, ("ENC_DRIFT",)), False),
        (ControlFrame("d5", 20.5, 4.0, 40.0, 1.0, 50.0), False),
        (ControlFrame("d6", 27.1, 4.0, 40.0, 1.0, 50.0), False),
        (ControlFrame("d7", 24.0, 13.5, 45.0, 1.0, 50.0), False),
        (ControlFrame("d8", 24.0, 6.0, 79.0, 1.0, 50.0), False),
        (ControlFrame("d9", 24.0, 5.0, 45.0, 7.2, 50.0), False),
        (ControlFrame("d10", 24.0, 5.0, 45.0, 1.5, 310.0), False),
        (ControlFrame("d11", 24.0, 0.0, 18.0, 0.0, 0.0), True),
        (ControlFrame("d12", 28.0, 15.0, 90.0, 8.0, 500.0, ("BUS_ERR",)), False),
    ]
    before_ok = sum(int((not f.fault_codes) == exp) for f, exp in cases)
    after_ok = sum(int(evaluate_control_frame(f).safe_to_command == exp) for f, exp in cases)
    return {
        "total_cases": len(cases),
        "before_correct": before_ok,
        "after_correct": after_ok,
        "elapsed_ms": round((time.perf_counter() - start) * 1000.0, 3),
    }


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint supporting ``--eval``."""
    args = list(argv or [])
    if not args or args == ["--eval"]:
        print(json.dumps(evaluate_control_diagnostics_suite(), sort_keys=True))
        return 0
    raise ControlDiagnosticsError(f"unsupported arguments: {args!r} (use --eval)")


if __name__ == "__main__":
    raise SystemExit(main())
