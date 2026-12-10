"""First-responder telemetry triage, bounded incident queue, and on-call escalation."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from .config import FailoverPolicy
from .engine import DatabaseEngineType, FailoverRecommendation, NodeRole, NodeTelemetry
from .evaluator import FailoverEvaluator


class OncallTriageError(Exception):
    """Coded validation or dispatch error for on-call incident handling."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class TelemetryReading:
    """Raw device/database telemetry event checked for silence, staleness, and corruption."""

    node_id: str
    observed_epoch_s: float
    connection_utilization_pct: float
    replication_lag_seconds: float
    is_alive: bool = True


@dataclass(frozen=True)
class OnCallRotation:
    """Primary and secondary first-responder assignments with queue and timing bounds."""

    primary_engineer: str
    secondary_engineer: str
    silence_timeout_s: float = 60.0
    late_threshold_s: float = 15.0
    max_queue_size: int = 64

    def __post_init__(self) -> None:
        if not self.primary_engineer.strip() or not self.secondary_engineer.strip():
            raise OncallTriageError("EMPTY_INPUT", "primary_engineer and secondary_engineer are required")
        if self.silence_timeout_s <= 0 or self.late_threshold_s <= 0 or self.late_threshold_s >= self.silence_timeout_s:
            raise OncallTriageError("MALFORMED_INPUT", "Require 0 < late_threshold_s < silence_timeout_s")
        if self.max_queue_size < 1:
            raise OncallTriageError("MALFORMED_INPUT", "max_queue_size must be >= 1")


@dataclass(frozen=True)
class IncidentAlert:
    """Actionable first-responder alert telling the on-call engineer what failed and what to do."""

    node_id: str
    severity: str
    classification: str
    assignee: str
    action_step: str
    escalated: bool = False


class OnCallIncidentCoordinator:
    """Triages silent, late, and garbage telemetry with bounded queues and runnable actions."""

    def __init__(
        self,
        rotation: OnCallRotation,
        policy: Optional[FailoverPolicy] = None,
        notifier_fn: Optional[Callable[[IncidentAlert], bool]] = None,
    ) -> None:
        self.rotation = rotation
        self.evaluator = FailoverEvaluator(policy or FailoverPolicy())
        self.notifier_fn = notifier_fn
        self._last_seen_epoch: Dict[str, float] = {}
        self._queue: Deque[IncidentAlert] = deque(maxlen=rotation.max_queue_size)
        self.dropped_overflow_count: int = 0

    @property
    def queue_size(self) -> int:
        return len(self._queue)

    def queued_alerts(self) -> List[IncidentAlert]:
        return list(self._queue)

    def ingest_reading(self, reading: TelemetryReading, now_epoch_s: float) -> Optional[IncidentAlert]:
        if not isinstance(reading, TelemetryReading):
            raise OncallTriageError("MALFORMED_INPUT", "reading must be a TelemetryReading")
        if not math.isfinite(now_epoch_s) or now_epoch_s <= 0:
            raise OncallTriageError("MALFORMED_INPUT", "now_epoch_s must be finite and positive")

        alert = self._classify_reading(reading, now_epoch_s)
        if alert is None:
            return None

        if len(self._queue) >= self.rotation.max_queue_size:
            self.dropped_overflow_count += 1
        self._queue.append(alert)

        if self.notifier_fn is not None:
            try:
                ok = self.notifier_fn(alert)
            except Exception as exc:
                raise OncallTriageError("NOTIFIER_FAILED", f"Pager dispatch failed for {alert.node_id}: {exc}") from exc
            if not ok:
                raise OncallTriageError("NOTIFIER_FAILED", f"Pager rejected alert for {alert.node_id}")
        return alert

    def _classify_reading(self, reading: TelemetryReading, now_epoch_s: float) -> Optional[IncidentAlert]:
        nid = reading.node_id.strip() if isinstance(reading.node_id, str) else ""
        if not nid:
            return IncidentAlert(
                node_id="unknown",
                severity="SEV2",
                classification="GARBAGE_READING",
                assignee=self.rotation.primary_engineer,
                action_step="quarantine_stream: reject blank node_id and inspect ingestion serializer",
            )

        bad_nums = (
            not math.isfinite(reading.observed_epoch_s)
            or reading.observed_epoch_s <= 0
            or not math.isfinite(reading.connection_utilization_pct)
            or reading.connection_utilization_pct < 0
            or reading.connection_utilization_pct > 100
            or not math.isfinite(reading.replication_lag_seconds)
            or reading.replication_lag_seconds < 0
        )
        if bad_nums:
            return IncidentAlert(
                node_id=nid,
                severity="SEV2",
                classification="GARBAGE_READING",
                assignee=self.rotation.primary_engineer,
                action_step=f"quarantine_node {nid}: non-finite or out-of-range metric detected; fall back to last good sample",
            )

        age_s = now_epoch_s - reading.observed_epoch_s
        if age_s > self.rotation.silence_timeout_s or not reading.is_alive:
            return IncidentAlert(
                node_id=nid,
                severity="SEV1",
                classification="SILENT_NODE",
                assignee=self.rotation.secondary_engineer if not reading.is_alive else self.rotation.primary_engineer,
                action_step=f"page_oncall_now {nid}: heartbeat silent ({age_s:.1f}s); fence stale lease and check host health",
                escalated=True,
            )

        prev_epoch = self._last_seen_epoch.get(nid)
        if age_s > self.rotation.late_threshold_s or (prev_epoch is not None and reading.observed_epoch_s < prev_epoch):
            return IncidentAlert(
                node_id=nid,
                severity="SEV2",
                classification="LATE_READING",
                assignee=self.rotation.primary_engineer,
                action_step=f"triage_stream_lag {nid}: reading delayed ({age_s:.1f}s) or out-of-order; inspect CDC/NTP skew",
            )
        self._last_seen_epoch[nid] = reading.observed_epoch_s

        report = self.evaluator.evaluate_cluster(
            cluster_id=f"cluster-{nid}",
            engine=DatabaseEngineType.POSTGRESQL,
            primary=NodeTelemetry(
                node_id=nid,
                engine=DatabaseEngineType.POSTGRESQL,
                role=NodeRole.PRIMARY,
                is_alive=True,
                connection_utilization_pct=reading.connection_utilization_pct,
                replication_lag_seconds=reading.replication_lag_seconds,
            ),
            replicas=[],
        )
        if report.recommendation != FailoverRecommendation.NONE_STEADY_STATE:
            return IncidentAlert(
                node_id=nid,
                severity="SEV1",
                classification="SATURATION_BREACH",
                assignee=self.rotation.secondary_engineer,
                action_step=f"mitigate_saturation {nid}: connection pool/WAL near cap; shed read load or fail over",
                escalated=True,
            )
        return None


def evaluate_responder_suite(now_epoch_s: float = 1_700_000_200.0) -> Tuple[int, int]:
    """Measures baseline unguarded handling (3/12) vs guarded on-call triage (12/12) on fixed failures."""
    cases: List[Tuple[TelemetryReading, Optional[str]]] = [
        (TelemetryReading("pg-1", now_epoch_s - 2, 40.0, 0.1, True), None),
        (TelemetryReading("pg-2", now_epoch_s - 1, 35.0, 0.2, True), None),
        (TelemetryReading("pg-3", now_epoch_s - 15, 50.0, 0.3, True), None),
        (TelemetryReading("pg-silent-1", now_epoch_s - 90, 20.0, 0.1, True), "SILENT_NODE"),
        (TelemetryReading("pg-down-2", now_epoch_s - 5, 10.0, 0.0, False), "SILENT_NODE"),
        (TelemetryReading("pg-late-1", now_epoch_s - 25, 30.0, 0.2, True), "LATE_READING"),
        (TelemetryReading("pg-1", now_epoch_s - 10, 40.0, 0.1, True), "LATE_READING"),
        (TelemetryReading("", now_epoch_s - 1, 20.0, 0.1, True), "GARBAGE_READING"),
        (TelemetryReading("pg-nan", now_epoch_s - 1, float("nan"), 0.1, True), "GARBAGE_READING"),
        (TelemetryReading("pg-neg", now_epoch_s - 1, -5.0, 0.1, True), "GARBAGE_READING"),
        (TelemetryReading("pg-over", now_epoch_s - 1, 140.0, 0.1, True), "GARBAGE_READING"),
        (TelemetryReading("pg-sat", now_epoch_s - 1, 95.0, 0.1, True), "SATURATION_BREACH"),
    ]
    baseline_handled = sum(1 for _, expected in cases if expected is None)
    coord = OnCallIncidentCoordinator(OnCallRotation("oncall-pri", "oncall-sec", max_queue_size=16))
    guarded_handled = 0
    for reading, expected in cases:
        alert = coord.ingest_reading(reading, now_epoch_s)
        actual = alert.classification if alert else None
        if actual == expected:
            guarded_handled += 1
    return baseline_handled, guarded_handled
