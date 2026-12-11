"""PostgreSQL target adapter delegating to unchanged PostgresTelemetryParser."""

from typing import Any, Dict, Optional

from sentinel.engine import DatabaseEngineType, NodeTelemetry
from sentinel.postgres import PostgresTelemetryParser
from sentinel.targets.base import TargetCapabilities

POSTGRES_CAPABILITIES = TargetCapabilities(
    supports_wal_log_space=True,
    supports_deadlock_counter=True,
    supports_sync_commit_flag=True,
    supports_replica_lag_seconds=True,
    supports_connection_utilization=True,
    supports_cache_hit_ratio=True,
    notes="Uses pg_stat_activity, pg_stat_database, and pg_stat_replication.",
)


class PostgresTarget:
    """DataStoreTarget implementation wrapping PostgresTelemetryParser without behavior changes."""

    engine = DatabaseEngineType.POSTGRESQL
    capabilities = POSTGRES_CAPABILITIES

    def parse_primary_telemetry(
        self,
        node_id: str,
        primary_data: Dict[str, Any],
        secondary_data: Optional[Dict[str, Any]] = None,
    ) -> NodeTelemetry:
        if not isinstance(primary_data, dict):
            raise ValueError("PostgreSQL activity payload must be a dict")
        db_data = secondary_data if isinstance(secondary_data, dict) else {}
        return PostgresTelemetryParser.parse_primary_telemetry(
            node_id, primary_data, db_data
        )

    def parse_replica_telemetry(
        self,
        node_id: str,
        replica_row: Dict[str, Any],
    ) -> NodeTelemetry:
        if not isinstance(replica_row, dict):
            raise ValueError("PostgreSQL replication row must be a dict")
        return PostgresTelemetryParser.parse_standby_telemetry(node_id, replica_row)
