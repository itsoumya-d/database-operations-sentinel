"""Target interface and capability declaration shared by all database backends."""

from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol

from sentinel.engine import DatabaseEngineType, NodeTelemetry


@dataclass(frozen=True)
class TargetCapabilities:
    """Explicit telemetry features supported or omitted by a database target."""

    supports_wal_log_space: bool
    supports_deadlock_counter: bool
    supports_sync_commit_flag: bool
    supports_replica_lag_seconds: bool
    supports_connection_utilization: bool
    supports_cache_hit_ratio: bool
    notes: str = ""


class DataStoreTarget(Protocol):
    """Protocol implemented by every database telemetry target on the shared core."""

    engine: DatabaseEngineType
    capabilities: TargetCapabilities

    def parse_primary_telemetry(
        self,
        node_id: str,
        primary_data: Dict[str, Any],
        secondary_data: Optional[Dict[str, Any]] = None,
    ) -> NodeTelemetry: ...

    def parse_replica_telemetry(
        self,
        node_id: str,
        replica_row: Dict[str, Any],
    ) -> NodeTelemetry: ...
