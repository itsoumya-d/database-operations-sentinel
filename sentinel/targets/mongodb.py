"""MongoDB replica-set target adapter parsing serverStatus and replSetGetStatus telemetry."""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sentinel.engine import DatabaseEngineType, NodeRole, NodeTelemetry, SyncState
from sentinel.targets.base import TargetCapabilities

MONGODB_CAPABILITIES = TargetCapabilities(
    supports_wal_log_space=False,
    supports_deadlock_counter=False,
    supports_sync_commit_flag=False,
    supports_replica_lag_seconds=True,
    supports_connection_utilization=True,
    supports_cache_hit_ratio=True,
    notes="MongoDB serverStatus/replSetGetStatus omit SQL WAL% and deadlock counters; lag derives from optimeDate.",
)


def _parse_iso_utc(raw: str) -> datetime:
    normalized = str(raw).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _compute_connection_pct(server_status: Dict[str, Any]) -> float:
    conns = server_status.get("connections")
    if not isinstance(conns, dict):
        return 0.0
    current = float(conns.get("current", 0.0))
    available = float(conns.get("available", 0.0))
    total = current + available
    if current < 0 or available < 0:
        raise ValueError("MongoDB serverStatus connections must be non-negative")
    return (current / total * 100.0) if total > 0 else 0.0


def _compute_cache_hit_pct(server_status: Dict[str, Any]) -> float:
    wt = server_status.get("wiredTiger")
    if not isinstance(wt, dict):
        return 99.0
    cache = wt.get("cache")
    if not isinstance(cache, dict):
        return 99.0
    requested = float(cache.get("pages requested from the cache", 0.0))
    read_into = float(cache.get("pages read into cache", 0.0))
    if requested <= 0:
        return 100.0
    hit_ratio = max(0.0, min(100.0, (requested - read_into) / requested * 100.0))
    return hit_ratio


class MongoDBTarget:
    """DataStoreTarget implementation for MongoDB serverStatus and replSetGetStatus payloads."""

    engine = DatabaseEngineType.MONGODB
    capabilities = MONGODB_CAPABILITIES

    def parse_primary_telemetry(
        self,
        node_id: str,
        primary_data: Dict[str, Any],
        secondary_data: Optional[Dict[str, Any]] = None,
    ) -> NodeTelemetry:
        if not isinstance(primary_data, dict):
            raise ValueError("MongoDB serverStatus payload must be a dict")
        ok_flag = primary_data.get("ok", 1)
        is_alive = bool(primary_data.get("is_alive", ok_flag == 1))
        conn_pct = _compute_connection_pct(primary_data)
        cache_hit = _compute_cache_hit_pct(primary_data)

        return NodeTelemetry(
            node_id=node_id,
            engine=DatabaseEngineType.MONGODB,
            role=NodeRole.PRIMARY,
            is_alive=is_alive,
            sync_state=SyncState.SYNCHRONIZED,
            replication_lag_seconds=0.0,
            connection_utilization_pct=conn_pct,
            transaction_log_used_pct=0.0,
            deadlocks_last_interval=0,
            cache_hit_ratio_pct=cache_hit,
            details={"connections": primary_data.get("connections", {})},
        )

    def parse_replica_telemetry(
        self,
        node_id: str,
        replica_row: Dict[str, Any],
    ) -> NodeTelemetry:
        if not isinstance(replica_row, dict):
            raise ValueError("MongoDB replSetGetStatus member row must be a dict")
        state_str = str(replica_row.get("stateStr", "SECONDARY")).upper()
        role = NodeRole.WITNESS if state_str == "ARBITER" else NodeRole.REPLICA
        health = replica_row.get("health", 1)
        is_alive = bool(replica_row.get("is_alive", health == 1))

        if "lagSeconds" in replica_row:
            lag_seconds = max(0.0, float(replica_row["lagSeconds"]))
        elif "optimeDate" in replica_row and "primaryOptimeDate" in replica_row:
            member_dt = _parse_iso_utc(replica_row["optimeDate"])
            primary_dt = _parse_iso_utc(replica_row["primaryOptimeDate"])
            lag_seconds = max(0.0, (primary_dt - member_dt).total_seconds())
        else:
            lag_seconds = 0.0

        sync_state = (
            SyncState.NOT_SYNCHRONIZING
            if not is_alive or state_str in ("RECOVERING", "STARTUP2", "DOWN")
            else SyncState.SYNCHRONIZED
            if lag_seconds == 0.0
            else SyncState.ASYNCHRONOUS
        )

        return NodeTelemetry(
            node_id=node_id,
            engine=DatabaseEngineType.MONGODB,
            role=role,
            is_alive=is_alive,
            sync_state=sync_state,
            replication_lag_seconds=lag_seconds,
            connection_utilization_pct=float(replica_row.get("connection_utilization_pct", 10.0)),
            transaction_log_used_pct=0.0,
            deadlocks_last_interval=0,
            cache_hit_ratio_pct=float(replica_row.get("cache_hit_ratio_pct", 99.0)),
            details={"stateStr": state_str, "health": health},
        )
