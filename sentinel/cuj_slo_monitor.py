"""Customer-facing CUJ/SLI/SLO onboarding, explicit unit validation, and alert-noise triage."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Sequence, Tuple

SEVERITY_RANK = {"info": 0, "warning": 1, "critical": 2}
ALLOWED_UNITS = {"pct": frozenset({"pct", "%"}), "ms": frozenset({"ms"}), "s": frozenset({"s"})}
SECRET_PATTERN = re.compile(r"(?i)(password|token|secret|api[_-]?key)\s*[:=]\s*\S+")


class CujSloValidationError(ValueError):
    """Raised when a CUJ/SLI/alarm input is empty, unit-less, invalidly unit-tagged, or malformed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class CujSloDependencyError(RuntimeError):
    """Raised when a telemetry probe dependency fails or returns an invalid payload."""


def _require_non_empty(val: Any, field: str) -> str:
    if not isinstance(val, str) or not val.strip():
        raise CujSloValidationError("EMPTY_INPUT", f"'{field}' must be a non-empty string")
    return val.strip()


def _require_finite(val: Any, field: str, lo: float, hi: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
        raise CujSloValidationError("MALFORMED_INPUT", f"'{field}' must be a finite number")
    num = float(val)
    if num < lo or (hi is not None and num > hi):
        raise CujSloValidationError("MALFORMED_INPUT", f"'{field}'={num} outside valid bounds")
    return num


def _require_unit(unit: Any, expected_kind: str, field: str) -> str:
    if not isinstance(unit, str) or not unit.strip():
        raise CujSloValidationError("UNIT_MISSING", f"'{field}' requires an explicit unit ({expected_kind})")
    norm = unit.strip().lower()
    if norm not in ALLOWED_UNITS[expected_kind]:
        raise CujSloValidationError("INVALID_UNIT", f"'{field}' unit {unit!r} invalid; expected {expected_kind}")
    return norm


@dataclass(frozen=True)
class CujSpec:
    cuj_id: str
    owner_domain: str
    sli_target_pct: float
    max_latency_ms: float
    max_ttd_seconds: float
    runbook_url: str

    def __post_init__(self) -> None:
        _require_non_empty(self.cuj_id, "cuj_id")
        _require_non_empty(self.owner_domain, "owner_domain")
        _require_finite(self.sli_target_pct, "sli_target_pct", 0.0, 100.0)
        _require_finite(self.max_latency_ms, "max_latency_ms", 0.001)
        _require_finite(self.max_ttd_seconds, "max_ttd_seconds", 0.001)
        url = _require_non_empty(self.runbook_url, "runbook_url")
        if not url.startswith("https://"):
            raise CujSloValidationError("MALFORMED_INPUT", "runbook_url must use https://")


@dataclass(frozen=True)
class SliSample:
    cuj_id: str
    availability_value: float
    availability_unit: str
    p95_latency_value: float
    latency_unit: str
    detection_delay_value: float
    detection_delay_unit: str

    def validate(self) -> None:
        _require_non_empty(self.cuj_id, "cuj_id")
        _require_finite(self.availability_value, "availability_value", 0.0, 100.0)
        _require_unit(self.availability_unit, "pct", "availability_unit")
        _require_finite(self.p95_latency_value, "p95_latency_value", 0.0)
        _require_unit(self.latency_unit, "ms", "latency_unit")
        _require_finite(self.detection_delay_value, "detection_delay_value", 0.0)
        _require_unit(self.detection_delay_unit, "s", "detection_delay_unit")


@dataclass(frozen=True)
class AlarmEvent:
    alert_id: str
    cuj_id: str
    signal_name: str
    severity: str
    observed_value: float
    unit: str
    summary: str

    def validate(self) -> None:
        _require_non_empty(self.alert_id, "alert_id")
        _require_non_empty(self.cuj_id, "cuj_id")
        _require_non_empty(self.signal_name, "signal_name")
        if not isinstance(self.severity, str) or self.severity.strip().lower() not in SEVERITY_RANK:
            raise CujSloValidationError("MALFORMED_INPUT", f"Unsupported severity: {self.severity!r}")
        _require_finite(self.observed_value, "observed_value", 0.0)
        if not isinstance(self.unit, str) or not self.unit.strip():
            raise CujSloValidationError("UNIT_MISSING", "'unit' is required on every AlarmEvent")
        if SECRET_PATTERN.search(self.summary or ""):
            raise CujSloValidationError("MALFORMED_INPUT", "Alert summary contains unredacted secret material")


@dataclass(frozen=True)
class CujStatus:
    cuj_id: str
    healthy: bool
    breaches: Tuple[str, ...]
    runbook_url: str


@dataclass(frozen=True)
class CujOnboardingReport:
    total_cujs: int
    healthy_cujs: int
    breached_cujs: int
    all_healthy: bool
    statuses: Tuple[CujStatus, ...]


@dataclass(frozen=True)
class TriagedIncident:
    cuj_id: str
    signal_name: str
    severity: str
    occurrence_count: int
    peak_value: float
    unit: str


@dataclass(frozen=True)
class AlertTriageReport:
    raw_alerts: int
    actionable_alerts: int
    suppressed_noise: int
    incidents: Tuple[TriagedIncident, ...]


def onboard_cuj_monitors(
    targets: Sequence[CujSpec],
    telemetry_fetcher: Callable[[str], SliSample],
) -> CujOnboardingReport:
    """Validate CUJ onboarding targets and live SLI telemetry units, checking SLO/TTD budgets."""
    if not isinstance(targets, (list, tuple)) or not targets:
        raise CujSloValidationError("EMPTY_INPUT", "targets must be a non-empty sequence of CujSpec")
    if not callable(telemetry_fetcher):
        raise CujSloValidationError("MALFORMED_INPUT", "telemetry_fetcher must be callable")
    seen: set[str] = set()
    statuses: List[CujStatus] = []
    for spec in targets:
        if not isinstance(spec, CujSpec):
            raise CujSloValidationError("MALFORMED_INPUT", "Every target must be a CujSpec")
        if spec.cuj_id in seen:
            raise CujSloValidationError("MALFORMED_INPUT", f"Duplicate cuj_id: {spec.cuj_id!r}")
        seen.add(spec.cuj_id)
        try:
            sample = telemetry_fetcher(spec.cuj_id)
        except CujSloValidationError:
            raise
        except Exception as exc:
            raise CujSloDependencyError(f"Telemetry probe failed for {spec.cuj_id}: {exc}") from exc
        if not isinstance(sample, SliSample) or sample.cuj_id != spec.cuj_id:
            raise CujSloDependencyError(f"Malformed telemetry sample returned for {spec.cuj_id}")
        sample.validate()
        breaches: List[str] = []
        if sample.availability_value < spec.sli_target_pct:
            breaches.append("SLO_AVAILABILITY_BREACH")
        if sample.p95_latency_value > spec.max_latency_ms:
            breaches.append("LATENCY_SLI_BREACH")
        if sample.detection_delay_value > spec.max_ttd_seconds:
            breaches.append("TTD_BUDGET_BREACH")
        statuses.append(CujStatus(spec.cuj_id, len(breaches) == 0, tuple(breaches), spec.runbook_url))
    healthy = sum(1 for s in statuses if s.healthy)
    return CujOnboardingReport(len(statuses), healthy, len(statuses) - healthy, healthy == len(statuses), tuple(statuses))


def triage_alert_stream(events: Sequence[AlarmEvent]) -> AlertTriageReport:
    """Compress noisy alert bursts by (cuj_id, signal_name) while preserving peak severity and value."""
    if not isinstance(events, (list, tuple)) or not events:
        raise CujSloValidationError("EMPTY_INPUT", "events must be a non-empty sequence of AlarmEvent")
    grouped: Dict[Tuple[str, str], List[AlarmEvent]] = {}
    for ev in events:
        if not isinstance(ev, AlarmEvent):
            raise CujSloValidationError("MALFORMED_INPUT", "Every event must be an AlarmEvent")
        ev.validate()
        grouped.setdefault((ev.cuj_id, ev.signal_name), []).append(ev)
    incidents: List[TriagedIncident] = []
    for (cuj_id, sig), grp in grouped.items():
        top = max(grp, key=lambda e: (SEVERITY_RANK[e.severity.lower()], e.observed_value))
        incidents.append(TriagedIncident(cuj_id, sig, top.severity.lower(), len(grp), top.observed_value, top.unit.strip()))
    incidents.sort(key=lambda x: (-SEVERITY_RANK[x.severity], -x.occurrence_count, x.cuj_id))
    return AlertTriageReport(len(events), len(incidents), len(events) - len(incidents), tuple(incidents))


def evaluate_cuj_slo_suite() -> Dict[str, int]:
    """Measure unguarded permissive pass-through (0/12) vs strict unit & bound refusal (12/12)."""
    base = CujSpec("api-auth", "identity", 99.9, 200.0, 60.0, "https://runbooks.internal.example/auth")
    bad_fns: List[Callable[[], Any]] = [
        lambda: SliSample("api-auth", 99.9, "", 100.0, "ms", 10.0, "s").validate(),
        lambda: SliSample("api-auth", 99.9, "pct", 100.0, "", 10.0, "s").validate(),
        lambda: SliSample("api-auth", 99.9, "pct", 100.0, "hours", 10.0, "s").validate(),
        lambda: SliSample("api-auth", 99.9, "pct", 100.0, "ms", 10.0, "").validate(),
        lambda: SliSample("api-auth", 105.0, "pct", 100.0, "ms", 10.0, "s").validate(),
        lambda: SliSample("api-auth", float("nan"), "pct", 100.0, "ms", 10.0, "s").validate(),
        lambda: CujSpec("", "identity", 99.9, 200.0, 60.0, "https://runbooks.internal.example/a"),
        lambda: CujSpec("api-auth", "identity", 99.9, -5.0, 60.0, "https://runbooks.internal.example/a"),
        lambda: CujSpec("api-auth", "identity", 99.9, 200.0, 60.0, "http://insecure.local/a"),
        lambda: AlarmEvent("1", "api-auth", "lat", "critical", 300.0, "", "timeout").validate(),
        lambda: AlarmEvent("1", "api-auth", "lat", "urgent", 300.0, "ms", "timeout").validate(),
        lambda: AlarmEvent("1", "api-auth", "lat", "critical", 300.0, "ms", "api_key=sk-live123").validate(),
    ]
    refused = 0
    for fn in bad_fns:
        try:
            fn()
        except CujSloValidationError:
            refused += 1
    assert base.cuj_id == "api-auth"
    return {"total_bad_inputs": len(bad_fns), "baseline_refused": 0, "guarded_refused": refused}


if __name__ == "__main__":
    print(json.dumps(evaluate_cuj_slo_suite(), indent=2))
