//! Gates database failover proposals against verification verdicts. The Rust version of `evaluate_verified_proposals` in `integrations/surface-karya/adapter.py`.
#![forbid(unsafe_code)]

use std::error::Error;
use std::fmt;

/// Error returned when proposal records, verification payloads, or enum values violate the contract.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AdapterError {
    /// Raised when no proposals are supplied.
    EmptyRecords,
    /// Raised when a cluster identifier is blank after trimming.
    EmptyClusterId(usize),
    /// Raised when `verification.score` falls outside `0..=100` or is non-finite.
    InvalidScore(usize),
    /// Raised when an engine, role, or sync-state string is unrecognized.
    InvalidEnum(String),
    /// Raised when a policy threshold is invalid.
    InvalidPolicy(String),
}

impl fmt::Display for AdapterError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::EmptyRecords => write!(f, "records must contain at least one proposal"),
            Self::EmptyClusterId(i) => write!(f, "record {i} requires non-empty cluster_id"),
            Self::InvalidScore(i) => {
                write!(f, "record {i} verification.score must be between 0 and 100")
            }
            Self::InvalidEnum(msg) => write!(f, "invalid enum value: {msg}"),
            Self::InvalidPolicy(msg) => write!(f, "invalid policy: {msg}"),
        }
    }
}

impl Error for AdapterError {}

/// Supported database engine families matching `DatabaseEngineType`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DatabaseEngine {
    /// PostgreSQL cluster.
    Postgresql,
    /// Microsoft SQL Server cluster.
    SqlServer,
    /// Azure SQL cluster.
    AzureSql,
    /// MongoDB cluster.
    Mongodb,
}

impl DatabaseEngine {
    /// Parses an engine identifier string.
    pub fn parse(value: &str) -> Result<Self, AdapterError> {
        match value {
            "postgresql" => Ok(Self::Postgresql),
            "sql_server" => Ok(Self::SqlServer),
            "azure_sql" => Ok(Self::AzureSql),
            "mongodb" => Ok(Self::Mongodb),
            other => Err(AdapterError::InvalidEnum(other.to_string())),
        }
    }
}

/// Supported node roles matching `NodeRole`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum NodeRole {
    /// Active primary node.
    Primary,
    /// Hot standby node.
    Standby,
    /// Read/failover replica node.
    Replica,
    /// Witness quorum node.
    Witness,
}

impl NodeRole {
    /// Parses a node role string.
    pub fn parse(value: &str) -> Result<Self, AdapterError> {
        match value {
            "primary" => Ok(Self::Primary),
            "standby" => Ok(Self::Standby),
            "replica" => Ok(Self::Replica),
            "witness" => Ok(Self::Witness),
            other => Err(AdapterError::InvalidEnum(other.to_string())),
        }
    }
}

/// Replication synchronization states matching `SyncState`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SyncState {
    /// Fully synchronized replica.
    Synchronized,
    /// Actively synchronizing replica.
    Synchronizing,
    /// Asynchronous replica.
    Asynchronous,
    /// Disconnected or non-synchronizing replica.
    NotSynchronizing,
    /// Unknown replication state.
    Unknown,
}

impl SyncState {
    /// Parses a replication sync-state string.
    pub fn parse(value: &str) -> Result<Self, AdapterError> {
        match value {
            "synchronized" => Ok(Self::Synchronized),
            "synchronizing" => Ok(Self::Synchronizing),
            "asynchronous" => Ok(Self::Asynchronous),
            "not_synchronizing" => Ok(Self::NotSynchronizing),
            "unknown" => Ok(Self::Unknown),
            other => Err(AdapterError::InvalidEnum(other.to_string())),
        }
    }
}

/// Failover policy thresholds matching `FailoverPolicy`.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct FailoverPolicy {
    /// Maximum acceptable replica lag in seconds.
    pub max_replication_lag_seconds: f64,
    /// Connection utilization threshold triggering manual review.
    pub max_connection_utilization_pct: f64,
    /// Transaction log utilization threshold triggering manual review.
    pub max_transaction_log_used_pct: f64,
    /// Minimum live replicas required for failover quorum.
    pub min_healthy_replicas: i64,
    /// Deadlock count threshold triggering manual review.
    pub max_deadlocks_per_minute: i64,
}

impl Default for FailoverPolicy {
    fn default() -> Self {
        Self {
            max_replication_lag_seconds: 5.0,
            max_connection_utilization_pct: 85.0,
            max_transaction_log_used_pct: 90.0,
            min_healthy_replicas: 1,
            max_deadlocks_per_minute: 5,
        }
    }
}

/// Verification verdict attached to one agent proposal.
#[derive(Debug, Clone, PartialEq)]
pub struct Verification {
    /// Whether external verification passed.
    pub passed: bool,
    /// Numeric score in `0.0..=100.0`.
    pub score: f64,
    /// Violation messages reported by the verifier.
    pub violations: Vec<String>,
}

/// Telemetry for one database node matching `NodeTelemetry`.
#[derive(Debug, Clone, PartialEq)]
pub struct NodeTelemetry {
    /// Unique identifier for the node.
    pub node_id: String,
    /// Database engine type.
    pub engine: DatabaseEngine,
    /// Node role inside the cluster.
    pub role: NodeRole,
    /// Whether the node is responsive.
    pub is_alive: bool,
    /// Current replication synchronization state.
    pub sync_state: SyncState,
    /// Replication lag behind primary in seconds.
    pub replication_lag_seconds: f64,
    /// Connection pool utilization percentage.
    pub connection_utilization_pct: f64,
    /// Transaction log usage percentage.
    pub transaction_log_used_pct: f64,
    /// Deadlocks counted in the latest interval.
    pub deadlocks_last_interval: i64,
}

/// One cluster failover proposal record.
#[derive(Debug, Clone, PartialEq)]
pub struct ProposalRecord {
    /// Cluster identifier.
    pub cluster_id: String,
    /// Verification payload produced before failover evaluation.
    pub verification: Verification,
    /// Cluster engine type.
    pub engine: DatabaseEngine,
    /// Optional primary node telemetry.
    pub primary: Option<NodeTelemetry>,
    /// Candidate replica telemetry list.
    pub replicas: Vec<NodeTelemetry>,
}

/// Outcome returned for one evaluated proposal.
#[derive(Debug, Clone, PartialEq)]
pub struct ProposalDecision {
    /// Trimmed cluster identifier.
    pub cluster_id: String,
    /// Whether the verification gate passed.
    pub verified: bool,
    /// Numeric verification score.
    pub score: f64,
    /// Recommendation string matching Python enum values.
    pub recommendation: String,
    /// Target replica ID when promotion is recommended.
    pub recommended_target_node_id: Option<String>,
    /// Violations preserved for blocked payloads, empty when verified.
    pub violations: Vec<String>,
}

/// Blocks unverified payloads and evaluates verified proposals against `policy`.
pub fn evaluate_verified_proposals(
    records: &[ProposalRecord],
    policy: Option<FailoverPolicy>,
) -> Result<Vec<ProposalDecision>, AdapterError> {
    if records.is_empty() {
        return Err(AdapterError::EmptyRecords);
    }
    let cfg = policy.unwrap_or_default();
    if cfg.min_healthy_replicas < 1
        || cfg.max_deadlocks_per_minute < 0
        || cfg.max_replication_lag_seconds < 0.0
    {
        return Err(AdapterError::InvalidPolicy("negative or zero limit".into()));
    }

    let mut out = Vec::with_capacity(records.len());
    for (index, record) in records.iter().enumerate() {
        let cluster_id = record.cluster_id.trim();
        if cluster_id.is_empty() {
            return Err(AdapterError::EmptyClusterId(index));
        }
        let score = record.verification.score;
        if !score.is_finite() || !(0.0..=100.0).contains(&score) {
            return Err(AdapterError::InvalidScore(index));
        }
        if !record.verification.passed {
            out.push(ProposalDecision {
                cluster_id: cluster_id.to_string(),
                verified: false,
                score,
                recommendation: "BLOCKED_UNVERIFIED_AGENT_PAYLOAD".to_string(),
                recommended_target_node_id: None,
                violations: record.verification.violations.clone(),
            });
            continue;
        }

        let (rec, target) = evaluate_cluster(record, cfg);
        out.push(ProposalDecision {
            cluster_id: cluster_id.to_string(),
            verified: true,
            score,
            recommendation: rec.to_string(),
            recommended_target_node_id: target,
            violations: Vec::new(),
        });
    }
    Ok(out)
}

fn evaluate_cluster(
    record: &ProposalRecord,
    cfg: FailoverPolicy,
) -> (&'static str, Option<String>) {
    match &record.primary {
        Some(p) if p.is_alive => {
            let saturated = p.connection_utilization_pct >= cfg.max_connection_utilization_pct
                || p.transaction_log_used_pct >= cfg.max_transaction_log_used_pct
                || p.deadlocks_last_interval >= cfg.max_deadlocks_per_minute;
            if saturated {
                ("DEGRADED_MANUAL_REVIEW_REQUIRED", None)
            } else {
                ("NONE_STEADY_STATE", None)
            }
        }
        _ => {
            let live: Vec<&NodeTelemetry> = record.replicas.iter().filter(|r| r.is_alive).collect();
            let live_count = live.len() as i64;
            if live_count < cfg.min_healthy_replicas {
                return ("BLOCKED_INSUFFICIENT_QUORUM", None);
            }
            let viable: Vec<&NodeTelemetry> = live
                .into_iter()
                .filter(|r| {
                    matches!(
                        r.sync_state,
                        SyncState::Synchronized | SyncState::Synchronizing
                    ) && r.replication_lag_seconds <= cfg.max_replication_lag_seconds
                })
                .collect();
            if viable.is_empty() {
                return ("BLOCKED_REPLICA_LAG_EXCEEDED", None);
            }
            let mut best = viable[0];
            for cand in viable.iter().skip(1) {
                if cand.replication_lag_seconds < best.replication_lag_seconds {
                    best = cand;
                }
            }
            ("PROMOTE_REPLICA", Some(best.node_id.clone()))
        }
    }
}
