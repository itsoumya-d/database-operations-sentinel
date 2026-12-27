# Notes: evaluate_verified_proposals

This crate ports `evaluate_verified_proposals` from `integrations/surface-karya/adapter.py` into safe, standard-library Rust, gating unverified proposals and running deterministic database failover evaluation on verified ones.

## Design decisions

1. **Typed domain enums and structs in stdlib Rust**: Representing `DatabaseEngine`, `NodeRole`, `SyncState`, `ProposalRecord`, and `ProposalDecision` with Rust types keeps the library free of external dependencies and pushes JSON decoding strictly to the parity test harness.
2. **Exact parity on `FailoverEvaluator` boundaries and tie-breaking**: Primary saturation uses inclusive `>=`, replica lag uses inclusive `<=`, and candidate selection picks the first replica achieving the minimum `replication_lag_seconds`, matching Python's `_to_node` default `cache_hit_ratio_pct = 99.0`.
3. **Structured `AdapterError` with `#![forbid(unsafe_code)]`**: Empty proposal batches, blank cluster IDs, scores outside `0..=100` (or non-finite), unknown enums, and invalid policy limits all return explicit error variants with zero `unwrap`, `expect`, or `panic` calls.

## Interviewer questions

1. Q: Why does `evaluate_verified_proposals` block unverified records before checking node telemetry?
   A: The verification gate is fail-closed: an agent payload that failed upstream verification must return `BLOCKED_UNVERIFIED_AGENT_PAYLOAD` with its violations intact rather than triggering failover evaluation.
2. Q: How do you handle `asynchronous` replicas with very low lag?
   A: Only `synchronized` and `synchronizing` replicas are eligible for promotion, so an asynchronous replica is disqualified even when its lag is below the 5.0 s limit.
3. Q: What happens when `primary` is present with `is_alive: false`?
   A: It enters the exact same replica-selection path as `primary: None`, checking quorum first (`BLOCKED_INSUFFICIENT_QUORUM`) and then lag/sync eligibility (`BLOCKED_REPLICA_LAG_EXCEEDED` or `PROMOTE_REPLICA`).
