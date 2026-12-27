use evaluate_verified_proposals::*;

fn node(
    id: &str,
    role: NodeRole,
    is_alive: bool,
    sync: SyncState,
    lag: f64,
    conn: f64,
) -> NodeTelemetry {
    NodeTelemetry {
        node_id: id.to_string(),
        engine: DatabaseEngine::Postgresql,
        role,
        is_alive,
        sync_state: sync,
        replication_lag_seconds: lag,
        connection_utilization_pct: conn,
        transaction_log_used_pct: 0.0,
        deadlocks_last_interval: 0,
    }
}

#[test]
fn normal_healthy_primary_returns_steady_state() {
    let rec = ProposalRecord {
        cluster_id: "pg-1".into(),
        verification: Verification {
            passed: true,
            score: 95.0,
            violations: vec![],
        },
        engine: DatabaseEngine::Postgresql,
        primary: Some(node(
            "p1",
            NodeRole::Primary,
            true,
            SyncState::Synchronized,
            0.0,
            40.0,
        )),
        replicas: vec![],
    };
    let got = evaluate_verified_proposals(&[rec], None).expect("valid");
    assert_eq!(got[0].recommendation, "NONE_STEADY_STATE");
}

#[test]
fn empty_records_is_rejected() {
    assert_eq!(
        evaluate_verified_proposals(&[], None),
        Err(AdapterError::EmptyRecords)
    );
}

#[test]
fn invalid_score_above_limit_is_rejected() {
    let rec = ProposalRecord {
        cluster_id: "pg-bad".into(),
        verification: Verification {
            passed: true,
            score: 101.0,
            violations: vec![],
        },
        engine: DatabaseEngine::Postgresql,
        primary: None,
        replicas: vec![],
    };
    assert_eq!(
        evaluate_verified_proposals(&[rec], None),
        Err(AdapterError::InvalidScore(0))
    );
}

#[test]
fn limit_lag_boundary_promotes_exact_threshold() {
    let rec = ProposalRecord {
        cluster_id: "pg-edge".into(),
        verification: Verification {
            passed: true,
            score: 100.0,
            violations: vec![],
        },
        engine: DatabaseEngine::Postgresql,
        primary: None,
        replicas: vec![node(
            "r1",
            NodeRole::Standby,
            true,
            SyncState::Synchronized,
            5.0,
            0.0,
        )],
    };
    let got = evaluate_verified_proposals(&[rec], None).expect("valid");
    assert_eq!(got[0].recommendation, "PROMOTE_REPLICA");
    assert_eq!(got[0].recommended_target_node_id.as_deref(), Some("r1"));
}

#[test]
fn negative_async_replica_is_blocked_for_lag() {
    let rec = ProposalRecord {
        cluster_id: "pg-async".into(),
        verification: Verification {
            passed: true,
            score: 90.0,
            violations: vec![],
        },
        engine: DatabaseEngine::Postgresql,
        primary: None,
        replicas: vec![node(
            "r1",
            NodeRole::Replica,
            true,
            SyncState::Asynchronous,
            0.1,
            0.0,
        )],
    };
    let got = evaluate_verified_proposals(&[rec], None).expect("valid");
    assert_eq!(got[0].recommendation, "BLOCKED_REPLICA_LAG_EXCEEDED");
}

#[test]
fn unicode_cluster_and_violations_are_preserved_when_unverified() {
    let rec = ProposalRecord {
        cluster_id: "clüster-東京".into(),
        verification: Verification {
            passed: false,
            score: 50.0,
            violations: vec!["café-違反".into()],
        },
        engine: DatabaseEngine::Postgresql,
        primary: None,
        replicas: vec![],
    };
    let got = evaluate_verified_proposals(&[rec], None).expect("valid");
    assert_eq!(got[0].cluster_id, "clüster-東京");
    assert_eq!(got[0].recommendation, "BLOCKED_UNVERIFIED_AGENT_PAYLOAD");
    assert_eq!(got[0].violations, vec!["café-違反"]);
}

#[test]
fn order_of_lowest_lag_selects_fastest_viable_replica() {
    let rec = ProposalRecord {
        cluster_id: "pg-order".into(),
        verification: Verification {
            passed: true,
            score: 92.0,
            violations: vec![],
        },
        engine: DatabaseEngine::Postgresql,
        primary: None,
        replicas: vec![
            node(
                "r-slow",
                NodeRole::Standby,
                true,
                SyncState::Synchronized,
                3.0,
                0.0,
            ),
            node(
                "r-fast",
                NodeRole::Standby,
                true,
                SyncState::Synchronizing,
                0.2,
                0.0,
            ),
        ],
    };
    let got = evaluate_verified_proposals(&[rec], None).expect("valid");
    assert_eq!(got[0].recommended_target_node_id.as_deref(), Some("r-fast"));
}
