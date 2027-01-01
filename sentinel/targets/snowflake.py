"""Snowflake target adapter parsing warehouse concurrency and failover-group refresh telemetry."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sentinel.engine import DatabaseEngineType, NodeRole, NodeTelemetry, SyncState
from sentinel.targets.base import TargetCapabilities

SNOWFLAKE_CAPABILITIES = TargetCapabilities(
    supports_wal_log_space=False,
    supports_deadlock_counter=False,
    supports_sync_commit_flag=False,
    supports_replica_lag_seconds=True,
    supports_connection_utilization=True,
    supports_cache_hit_ratio=True,
    notes="Snowflake warehouses/failover groups omit WAL%, deadlock counters, and sync commit flags; lag derives from refresh timestamps.",
)


def _parse_iso_utc(raw: str) -> datetime:
    normalized = str(raw).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _compute_concurrency_pct(payload: Dict[str, Any]) -> float:
    running = float(payload.get("running_queries", 0.0))
    queued = float(payload.get("queued_queries", 0.0))
    max_level = float(payload.get("max_concurrency_level", 0.0))
    if running < 0 or queued < 0 or max_level < 0:
        raise ValueError("Snowflake warehouse query counts and max_concurrency_level must be non-negative")
    if max_level == 0:
        return 0.0
    return max(0.0, min(100.0, (running + queued) / max_level * 100.0))


def _compute_cache_hit_pct(payload: Dict[str, Any]) -> float:
    if "bytes_scanned_cache_hit_pct" in payload:
        val = float(payload["bytes_scanned_cache_hit_pct"])
        if val < 0 or val > 100:
            raise ValueError("Snowflake bytes_scanned_cache_hit_pct must be in [0, 100]")
        return val
    return float(payload.get("cache_hit_ratio_pct", 99.0))


class SnowflakeTarget:
    """DataStoreTarget implementation for Snowflake warehouse and replication-group payloads."""

    engine = DatabaseEngineType.SNOWFLAKE
    capabilities = SNOWFLAKE_CAPABILITIES

    def parse_primary_telemetry(
        self,
        node_id: str,
        primary_data: Dict[str, Any],
        secondary_data: Optional[Dict[str, Any]] = None,
    ) -> NodeTelemetry:
        if not isinstance(primary_data, dict):
            raise ValueError("Snowflake warehouse payload must be a dict")
        state = str(primary_data.get("state", "STARTED")).strip().upper()
        is_alive = bool(primary_data.get("is_alive", state in ("STARTED", "RESUMING")))
        conn_pct = _compute_concurrency_pct(primary_data)
        cache_hit = _compute_cache_hit_pct(primary_data)
        return NodeTelemetry(
            node_id=node_id,
            engine=DatabaseEngineType.SNOWFLAKE,
            role=NodeRole.PRIMARY,
            is_alive=is_alive,
            sync_state=SyncState.SYNCHRONIZED,
            replication_lag_seconds=0.0,
            connection_utilization_pct=conn_pct,
            transaction_log_used_pct=0.0,
            deadlocks_last_interval=0,
            cache_hit_ratio_pct=cache_hit,
            details={"state": state, "running_queries": primary_data.get("running_queries", 0)},
        )

    def parse_replica_telemetry(
        self,
        node_id: str,
        replica_row: Dict[str, Any],
    ) -> NodeTelemetry:
        if not isinstance(replica_row, dict):
            raise ValueError("Snowflake replication-group row must be a dict")
        phase = str(replica_row.get("phase_name", "COMPLETED")).strip().upper()
        is_alive = bool(replica_row.get("is_alive", phase not in ("FAILED", "CANCELLED", "SUSPENDED")))
        if "lag_seconds" in replica_row:
            raw_lag = float(replica_row["lag_seconds"])
            if raw_lag < 0:
                raise ValueError("Snowflake lag_seconds must be non-negative")
            lag_seconds = raw_lag
        elif "last_refresh_at" in replica_row and "source_updated_at" in replica_row:
            refreshed = _parse_iso_utc(replica_row["last_refresh_at"])
            source_ts = _parse_iso_utc(replica_row["source_updated_at"])
            lag_seconds = max(0.0, (source_ts - refreshed).total_seconds())
        else:
            lag_seconds = 0.0

        sync_state = (
            SyncState.NOT_SYNCHRONIZING
            if not is_alive or phase in ("FAILED", "CANCELLED", "SUSPENDED")
            else SyncState.SYNCHRONIZED
            if lag_seconds == 0.0
            else SyncState.ASYNCHRONOUS
        )
        return NodeTelemetry(
            node_id=node_id,
            engine=DatabaseEngineType.SNOWFLAKE,
            role=NodeRole.REPLICA,
            is_alive=is_alive,
            sync_state=sync_state,
            replication_lag_seconds=lag_seconds,
            connection_utilization_pct=float(replica_row.get("connection_utilization_pct", 10.0)),
            transaction_log_used_pct=0.0,
            deadlocks_last_interval=0,
            cache_hit_ratio_pct=_compute_cache_hit_pct(replica_row),
            details={"phase_name": phase},
        )
