"""Bounded time-series workload capacity and saturation forecasting for database telemetry."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from typing import Any, List, Optional, Sequence


class CapacityForecastError(ValueError):
    """Raised when telemetry inputs, forecast policy bounds, or sample files are invalid."""


@dataclass(frozen=True)
class TelemetrySample:
    """Point-in-time telemetry observation for connection pool and WAL space utilization."""

    node_id: str
    timestamp_seconds: float
    connection_utilization_pct: Optional[float]
    wal_used_pct: Optional[float]


@dataclass(frozen=True)
class ForecastPolicy:
    """Operational saturation bounds, stale-gap threshold, and bounded window limit."""

    max_connection_pct: float = 85.0
    max_wal_pct: float = 90.0
    horizon_hours: float = 24.0
    max_stale_gap_seconds: float = 300.0
    max_samples: int = 500

    def __post_init__(self) -> None:
        if not (0.0 < self.max_connection_pct <= 100.0):
            raise CapacityForecastError("max_connection_pct must be in (0, 100]")
        if not (0.0 < self.max_wal_pct <= 100.0):
            raise CapacityForecastError("max_wal_pct must be in (0, 100]")
        if self.horizon_hours <= 0.0:
            raise CapacityForecastError("horizon_hours must be positive")
        if self.max_stale_gap_seconds <= 0.0:
            raise CapacityForecastError("max_stale_gap_seconds must be positive")
        if self.max_samples < 2:
            raise CapacityForecastError("max_samples must be at least 2")


@dataclass(frozen=True)
class CapacityForecastReport:
    """Deterministic capacity projection and telemetry health summary."""

    cluster_id: str
    samples_total: int
    samples_accepted: int
    samples_retained: int
    rejected_silent: int
    rejected_late: int
    rejected_garbage: int
    silent_gap_alert: bool
    slope_connection_pct_per_hour: float
    slope_wal_pct_per_hour: float
    hours_to_saturation: Optional[float]
    risk_level: str
    recommended_action: str


def _is_valid_pct(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and 0.0 <= float(val) <= 100.0


def _linear_slope_per_hour(xs_sec: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs_sec)
    if n < 2:
        return 0.0
    xs_hr = [(x - xs_sec[0]) / 3600.0 for x in xs_sec]
    mean_x = sum(xs_hr) / n
    mean_y = sum(ys) / n
    denom = sum((x - mean_x) ** 2 for x in xs_hr)
    if denom <= 0.0:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs_hr, ys))
    return numer / denom


def _eta_hours(current: float, threshold: float, slope_per_hr: float) -> Optional[float]:
    if current >= threshold:
        return 0.0
    if slope_per_hr <= 0.0:
        return None
    return max(0.0, (threshold - current) / slope_per_hr)


def load_forecast_samples(path: Path) -> List[TelemetrySample]:
    """Load telemetry sample records from a JSON array file."""
    target = Path(path)
    if not target.is_file():
        raise CapacityForecastError(f"Telemetry sample file not found: {target}")
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CapacityForecastError(f"Malformed telemetry sample file {target}: {exc}") from exc
    if not isinstance(raw, list):
        raise CapacityForecastError("Telemetry sample JSON must be a list of objects")
    samples: List[TelemetrySample] = []
    for item in raw:
        if not isinstance(item, dict) or not str(item.get("node_id") or "").strip():
            raise CapacityForecastError("Each telemetry record requires a non-empty 'node_id'")
        samples.append(
            TelemetrySample(
                node_id=str(item["node_id"]).strip(),
                timestamp_seconds=float(item["timestamp_seconds"]),
                connection_utilization_pct=item.get("connection_utilization_pct"),
                wal_used_pct=item.get("wal_used_pct"),
            )
        )
    return samples


def forecast_cluster_capacity(
    cluster_id: str,
    samples: Sequence[TelemetrySample],
    policy: Optional[ForecastPolicy] = None,
    now_seconds: Optional[float] = None,
) -> CapacityForecastReport:
    """Filter silent/late/garbage telemetry, apply bounded windowing, and forecast saturation ETA."""
    if not isinstance(cluster_id, str) or not cluster_id.strip():
        raise CapacityForecastError("cluster_id must be a non-empty string")
    if not samples:
        raise CapacityForecastError("Telemetry sample stream is empty")

    cfg = policy or ForecastPolicy()
    accepted: List[TelemetrySample] = []
    rejected_silent = 0
    rejected_late = 0
    rejected_garbage = 0
    max_seen_ts: Optional[float] = None

    for sample in samples:
        ts = sample.timestamp_seconds
        if not (isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts) and ts >= 0.0):
            rejected_garbage += 1
            continue
        if max_seen_ts is not None and ts < max_seen_ts:
            rejected_late += 1
            continue
        max_seen_ts = float(ts)
        if sample.connection_utilization_pct is None or sample.wal_used_pct is None:
            rejected_silent += 1
            continue
        if not (_is_valid_pct(sample.connection_utilization_pct) and _is_valid_pct(sample.wal_used_pct)):
            rejected_garbage += 1
            continue
        accepted.append(sample)

    retained = accepted[-cfg.max_samples :]
    if not retained:
        return CapacityForecastReport(
            cluster_id=cluster_id.strip(),
            samples_total=len(samples),
            samples_accepted=0,
            samples_retained=0,
            rejected_silent=rejected_silent,
            rejected_late=rejected_late,
            rejected_garbage=rejected_garbage,
            silent_gap_alert=True,
            slope_connection_pct_per_hour=0.0,
            slope_wal_pct_per_hour=0.0,
            hours_to_saturation=None,
            risk_level="CRITICAL",
            recommended_action="Check collector heartbeat and stream validity; zero usable samples.",
        )

    xs = [s.timestamp_seconds for s in retained]
    conns = [float(s.connection_utilization_pct) for s in retained]  # type: ignore[arg-type]
    wals = [float(s.wal_used_pct) for s in retained]  # type: ignore[arg-type]
    slope_conn = round(_linear_slope_per_hour(xs, conns), 4)
    slope_wal = round(_linear_slope_per_hour(xs, wals), 4)

    ref_now = xs[-1] if now_seconds is None else float(now_seconds)
    silent_gap = (ref_now - xs[-1]) > cfg.max_stale_gap_seconds
    etas = [
        eta
        for eta in (
            _eta_hours(conns[-1], cfg.max_connection_pct, slope_conn),
            _eta_hours(wals[-1], cfg.max_wal_pct, slope_wal),
        )
        if eta is not None
    ]
    min_eta = round(min(etas), 4) if etas else None

    if min_eta is not None and min_eta <= min(4.0, cfg.horizon_hours):
        risk = "CRITICAL"
        action = "Scale PgBouncer pool / partition time-series table and purge WAL before saturation."
    elif silent_gap or (min_eta is not None and min_eta <= cfg.horizon_hours):
        risk = "WARN"
        action = (
            "Verify exporter heartbeat and stale telemetry gap; prepare read/pool expansion."
            if silent_gap
            else "Schedule connection-pool scaling or partition archival within forecast window."
        )
    else:
        risk = "OK"
        action = "Capacity within configured saturation horizon; continue monitoring."

    if silent_gap and "heartbeat" not in action.lower():
        action = f"Verify exporter heartbeat and stale telemetry gap; {action}"

    return CapacityForecastReport(
        cluster_id=cluster_id.strip(),
        samples_total=len(samples),
        samples_accepted=len(accepted),
        samples_retained=len(retained),
        rejected_silent=rejected_silent,
        rejected_late=rejected_late,
        rejected_garbage=rejected_garbage,
        silent_gap_alert=silent_gap,
        slope_connection_pct_per_hour=slope_conn,
        slope_wal_pct_per_hour=slope_wal,
        hours_to_saturation=min_eta,
        risk_level=risk,
        recommended_action=action,
    )
