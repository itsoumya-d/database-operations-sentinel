import pytest

from sentinel.config import FailoverPolicy
from sentinel.engine import (
    DatabaseEngineType,
    FailoverRecommendation,
    NodeRole,
    SyncState,
)
from sentinel.evaluator import FailoverEvaluator
from sentinel.postgres import PostgresTelemetryParser
from sentinel.targets import (
    TARGET_CAPABILITIES,
    DataStoreTarget,
    MongoDBTarget,
    PostgresTarget,
    SnowflakeTarget,
    get_target,
    run_target_batch,
)

TARGETS = [PostgresTarget(), MongoDBTarget(), SnowflakeTarget()]

PRIMARY_FIXTURES = {
    DatabaseEngineType.POSTGRESQL: (
        "pg-primary-01",
        {"max_connections": 200, "active_connections": 50, "is_alive": True},
        {"blks_hit": 99500, "blks_read": 500, "deadlocks": 0, "wal_disk_utilization_pct": 25.0},
    ),
    DatabaseEngineType.MONGODB: (
        "mongo-primary-01",
        {
            "ok": 1,
            "connections": {"current": 50, "available": 150},
            "wiredTiger": {
                "cache": {
                    "bytes currently in the cache": 500_000_000,
                    "maximum bytes configured": 1_000_000_000,
                    "pages requested from the cache": 1000,
                    "pages read into cache": 5,
                }
            },
        },
        None,
    ),
    DatabaseEngineType.SNOWFLAKE: (
        "sf-wh-primary-01",
        {
            "state": "STARTED",
            "running_queries": 5,
            "queued_queries": 0,
            "max_concurrency_level": 20,
            "bytes_scanned_cache_hit_pct": 99.5,
        },
        None,
    ),
}

REPLICA_FIXTURES = {
    DatabaseEngineType.POSTGRESQL: (
        "pg-standby-01",
        {
            "sync_state": "sync",
            "replay_lag_seconds": 0.1,
            "is_connected": True,
            "connection_utilization_pct": 10.0,
            "wal_disk_utilization_pct": 20.0,
        },
    ),
    DatabaseEngineType.MONGODB: (
        "mongo-sec-01",
        {
            "name": "mongo-sec-01:27017",
            "stateStr": "SECONDARY",
            "health": 1,
            "optimeDate": "2026-12-11T06:00:00Z",
            "primaryOptimeDate": "2026-12-11T06:00:00Z",
            "connection_utilization_pct": 12.0,
            "cache_hit_ratio_pct": 99.5,
        },
    ),
    DatabaseEngineType.SNOWFLAKE: (
        "sf-sec-01",
        {
            "phase_name": "COMPLETED",
            "last_refresh_at": "2027-01-01T06:00:00Z",
            "source_updated_at": "2027-01-01T06:00:00Z",
            "connection_utilization_pct": 12.0,
            "cache_hit_ratio_pct": 99.5,
        },
    ),
}


@pytest.mark.parametrize("target", TARGETS, ids=lambda t: t.engine.value)
def test_conformance_primary_telemetry_and_steady_state(target: DataStoreTarget):
    node_id, primary_doc, secondary_doc = PRIMARY_FIXTURES[target.engine]
    primary = target.parse_primary_telemetry(node_id, primary_doc, secondary_doc)
    assert primary.engine == target.engine
    assert primary.role == NodeRole.PRIMARY
    assert primary.is_alive is True
    assert abs(primary.connection_utilization_pct - 25.0) < 0.01
    assert abs(primary.cache_hit_ratio_pct - 99.5) < 0.01

    report = FailoverEvaluator(FailoverPolicy()).evaluate_cluster(
        cluster_id=f"cluster-{target.engine.value}",
        engine=target.engine,
        primary=primary,
        replicas=[],
    )
    assert report.recommendation == FailoverRecommendation.NONE_STEADY_STATE


@pytest.mark.parametrize("target", TARGETS, ids=lambda t: t.engine.value)
def test_conformance_replica_promotion_on_primary_outage(target: DataStoreTarget):
    node_id, replica_doc = REPLICA_FIXTURES[target.engine]
    replica = target.parse_replica_telemetry(node_id, replica_doc)
    assert replica.engine == target.engine
    assert replica.is_replica() is True
    assert replica.is_alive is True
    assert replica.sync_state == SyncState.SYNCHRONIZED

    report = FailoverEvaluator(
        FailoverPolicy(max_replication_lag_seconds=2.0, min_healthy_replicas=1)
    ).evaluate_cluster(
        cluster_id=f"failover-{target.engine.value}",
        engine=target.engine,
        primary=None,
        replicas=[replica],
    )
    assert report.recommendation == FailoverRecommendation.PROMOTE_REPLICA
    assert report.recommended_target_node_id == node_id


@pytest.mark.parametrize("target", TARGETS, ids=lambda t: t.engine.value)
def test_conformance_capability_table_declares_gaps(target: DataStoreTarget):
    caps = TARGET_CAPABILITIES[target.engine]
    assert caps == target.capabilities
    assert caps.supports_connection_utilization is True
    assert caps.supports_replica_lag_seconds is True

    if target.engine == DatabaseEngineType.MONGODB:
        assert caps.supports_wal_log_space is False
        assert caps.supports_deadlock_counter is False
        assert caps.supports_sync_commit_flag is False
        mongo_primary = target.parse_primary_telemetry(
            "mongo-p",
            {"ok": 1, "connections": {"current": 10, "available": 90}},
        )
        assert mongo_primary.transaction_log_used_pct == 0.0
        assert mongo_primary.deadlocks_last_interval == 0
    elif target.engine == DatabaseEngineType.SNOWFLAKE:
        assert caps.supports_wal_log_space is False
        assert caps.supports_deadlock_counter is False
        assert caps.supports_sync_commit_flag is False
        sf_primary = target.parse_primary_telemetry(
            "sf-p",
            {"state": "STARTED", "running_queries": 2, "max_concurrency_level": 8},
        )
        assert sf_primary.transaction_log_used_pct == 0.0
        assert sf_primary.deadlocks_last_interval == 0
    else:
        assert caps.supports_wal_log_space is True
        assert caps.supports_deadlock_counter is True
        assert caps.supports_sync_commit_flag is True


def test_postgres_target_preserves_legacy_parser_output():
    activity = {"max_connections": 100, "active_connections": 40, "is_alive": True}
    db_data = {"blks_hit": 900, "blks_read": 100, "deadlocks": 1, "wal_disk_utilization_pct": 12.5}
    legacy = PostgresTelemetryParser.parse_primary_telemetry("pg-1", activity, db_data)
    via_target = PostgresTarget().parse_primary_telemetry("pg-1", activity, db_data)
    assert via_target == legacy


def test_mongodb_replica_optime_lag_and_unreachable_member():
    mongo = get_target(DatabaseEngineType.MONGODB)
    lagging = mongo.parse_replica_telemetry(
        "mongo-lag",
        {
            "stateStr": "SECONDARY",
            "health": 1,
            "optimeDate": "2026-12-11T06:00:00Z",
            "primaryOptimeDate": "2026-12-11T06:00:08Z",
        },
    )
    assert lagging.replication_lag_seconds == 8.0
    assert lagging.sync_state == SyncState.ASYNCHRONOUS

    arbiter = mongo.parse_replica_telemetry(
        "mongo-arb",
        {"stateStr": "ARBITER", "health": 1},
    )
    assert arbiter.role == NodeRole.WITNESS
    assert arbiter.is_replica() is False


def test_target_errors_on_unknown_engine_and_malformed_payload():
    with pytest.raises(ValueError, match="Unsupported target engine"):
        get_target("redis")  # type: ignore[arg-type]

    mongo = MongoDBTarget()
    with pytest.raises(ValueError, match="serverStatus"):
        mongo.parse_primary_telemetry("bad-mongo", "not-a-dict")  # type: ignore[arg-type]


def test_target_batch_invariant_rows_in_equals_out_plus_rejected():
    records = [
        {
            "kind": "primary",
            "node_id": "m-p1",
            "payload": {"ok": 1, "connections": {"current": 20, "available": 80}},
        },
        {
            "kind": "replica",
            "node_id": "m-r1",
            "payload": {
                "stateStr": "SECONDARY",
                "health": 1,
                "optimeDate": "2026-12-11T06:00:00Z",
                "primaryOptimeDate": "2026-12-11T06:00:01Z",
            },
        },
        {"kind": "primary", "node_id": "m-bad", "payload": None},
    ]
    summary = run_target_batch(DatabaseEngineType.MONGODB, records)
    assert summary["rows_in"] == 3
    assert summary["rows_out"] == 2
    assert summary["rows_rejected"] == 1
    assert summary["rows_in"] == summary["rows_out"] + summary["rows_rejected"]
    assert summary["elapsed_ms"] >= 0.0


def test_snowflake_replica_lag_failed_refresh_and_batch_conservation():
    sf = get_target(DatabaseEngineType.SNOWFLAKE)
    lagging = sf.parse_replica_telemetry(
        "sf-lag",
        {
            "phase_name": "COMPLETED",
            "last_refresh_at": "2027-01-01T06:00:00Z",
            "source_updated_at": "2027-01-01T06:00:12Z",
        },
    )
    assert lagging.replication_lag_seconds == 12.0
    assert lagging.sync_state == SyncState.ASYNCHRONOUS

    failed = sf.parse_replica_telemetry("sf-fail", {"phase_name": "FAILED"})
    assert failed.is_alive is False
    assert failed.sync_state == SyncState.NOT_SYNCHRONIZING

    with pytest.raises(ValueError, match="non-negative"):
        sf.parse_primary_telemetry("sf-neg", {"running_queries": -1, "max_concurrency_level": 8})

    sf_batch = run_target_batch(
        DatabaseEngineType.SNOWFLAKE,
        [
            {"kind": "primary", "node_id": "sf-p1", "payload": {"state": "STARTED", "running_queries": 4, "max_concurrency_level": 8}},
            {"kind": "replica", "node_id": "sf-r1", "payload": {"phase_name": "COMPLETED", "lag_seconds": 0.0}},
            {"kind": "primary", "node_id": "sf-bad", "payload": None},
        ],
    )
    assert sf_batch["rows_in"] == 3
    assert sf_batch["rows_out"] == 2
    assert sf_batch["rows_rejected"] == 1
    assert sf_batch["rows_in"] == sf_batch["rows_out"] + sf_batch["rows_rejected"]
