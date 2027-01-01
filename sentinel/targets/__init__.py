"""Target registry, capability table, and batch runner across supported data stores."""

import time
from typing import Any, Dict, Iterable, List

from sentinel.engine import DatabaseEngineType, NodeTelemetry
from sentinel.targets.base import DataStoreTarget, TargetCapabilities
from sentinel.targets.mongodb import MONGODB_CAPABILITIES, MongoDBTarget
from sentinel.targets.postgres import POSTGRES_CAPABILITIES, PostgresTarget
from sentinel.targets.snowflake import SNOWFLAKE_CAPABILITIES, SnowflakeTarget

TARGET_CAPABILITIES: Dict[DatabaseEngineType, TargetCapabilities] = {
    DatabaseEngineType.POSTGRESQL: POSTGRES_CAPABILITIES,
    DatabaseEngineType.MONGODB: MONGODB_CAPABILITIES,
    DatabaseEngineType.SNOWFLAKE: SNOWFLAKE_CAPABILITIES,
}

_REGISTRY: Dict[DatabaseEngineType, DataStoreTarget] = {
    DatabaseEngineType.POSTGRESQL: PostgresTarget(),
    DatabaseEngineType.MONGODB: MongoDBTarget(),
    DatabaseEngineType.SNOWFLAKE: SnowflakeTarget(),
}


def get_target(engine: DatabaseEngineType) -> DataStoreTarget:
    """Return the registered target implementation or fail loudly on unknown engines."""
    target = _REGISTRY.get(engine)
    if target is None:
        raise ValueError(f"Unsupported target engine: {engine!r}")
    return target


def run_target_batch(
    engine: DatabaseEngineType,
    records: Iterable[Dict[str, Any]],
) -> Dict[str, Any]:
    """Parse a batch of primary/replica payloads and return strict row accounting metrics."""
    target = get_target(engine)
    t0 = time.perf_counter()
    rows_in = 0
    telemetry: List[NodeTelemetry] = []
    rejected: List[Dict[str, Any]] = []

    for rec in records:
        rows_in += 1
        kind = rec.get("kind") if isinstance(rec, dict) else None
        node_id = str(rec.get("node_id", "")) if isinstance(rec, dict) else ""
        payload = rec.get("payload") if isinstance(rec, dict) else None
        secondary = rec.get("secondary_payload") if isinstance(rec, dict) else None
        try:
            if kind == "primary":
                telemetry.append(target.parse_primary_telemetry(node_id, payload, secondary))  # type: ignore[arg-type]
            elif kind == "replica":
                telemetry.append(target.parse_replica_telemetry(node_id, payload))  # type: ignore[arg-type]
            else:
                raise ValueError(f"Unknown telemetry record kind: {kind!r}")
        except Exception as exc:
            rejected.append({"node_id": node_id, "error": str(exc)})

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    rows_out = len(telemetry)
    rows_rejected = len(rejected)
    return {
        "engine": engine.value,
        "rows_in": rows_in,
        "rows_out": rows_out,
        "rows_rejected": rows_rejected,
        "elapsed_ms": round(elapsed_ms, 3),
        "telemetry": telemetry,
        "rejected": rejected,
    }


__all__ = [
    "DataStoreTarget",
    "MongoDBTarget",
    "PostgresTarget",
    "SnowflakeTarget",
    "TARGET_CAPABILITIES",
    "TargetCapabilities",
    "get_target",
    "run_target_batch",
]
