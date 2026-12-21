# Failover Policy Benchmark Results

Measured command: `python3 -m bench.run_benchmark`

| Metric | Naive Baseline | FailoverEvaluator |
| --- | --- | --- |
| Policy & safety controls passed | 6 / 12 | 12 / 12 (100.0%) |
| Median evaluation latency (p50) | - | 0.0049 ms |
| p95 evaluation latency | - | 0.3290 ms |

| Scenario | Expected | Naive Baseline | FailoverEvaluator | Latency (ms) |
| --- | --- | --- | --- | --- |
| `pg-steady-state` | `NONE_STEADY_STATE` | `NONE_STEADY_STATE` | `NONE_STEADY_STATE` | 0.3290 |
| `mssql-promote-lowest-lag` | `PROMOTE_REPLICA` | `PROMOTE_REPLICA` | `PROMOTE_REPLICA` | 0.0175 |
| `pg-split-brain-quorum-block` | `BLOCKED_INSUFFICIENT_QUORUM` | `BLOCKED_INSUFFICIENT_QUORUM` | `BLOCKED_INSUFFICIENT_QUORUM` | 0.0063 |
| `az-primary-conn-saturation` | `DEGRADED_MANUAL_REVIEW_REQUIRED` | `NONE_STEADY_STATE` | `DEGRADED_MANUAL_REVIEW_REQUIRED` | 0.0068 |
| `pg-tx-log-exhaustion` | `DEGRADED_MANUAL_REVIEW_REQUIRED` | `NONE_STEADY_STATE` | `DEGRADED_MANUAL_REVIEW_REQUIRED` | 0.0044 |
| `mssql-deadlock-storm` | `DEGRADED_MANUAL_REVIEW_REQUIRED` | `NONE_STEADY_STATE` | `DEGRADED_MANUAL_REVIEW_REQUIRED` | 0.0034 |
| `pg-lag-slo-breach` | `BLOCKED_REPLICA_LAG_EXCEEDED` | `PROMOTE_REPLICA` | `BLOCKED_REPLICA_LAG_EXCEEDED` | 0.0052 |
| `az-async-rpo-block` | `BLOCKED_REPLICA_LAG_EXCEEDED` | `PROMOTE_REPLICA` | `BLOCKED_REPLICA_LAG_EXCEEDED` | 0.0044 |
| `pg-tie-break-cache-hit` | `PROMOTE_REPLICA` | `PROMOTE_REPLICA` | `PROMOTE_REPLICA` | 0.0049 |
| `mssql-strict-quorum-block` | `BLOCKED_INSUFFICIENT_QUORUM` | `PROMOTE_REPLICA` | `BLOCKED_INSUFFICIENT_QUORUM` | 0.0031 |
| `pg-boundary-exact-lag-ok` | `PROMOTE_REPLICA` | `PROMOTE_REPLICA` | `PROMOTE_REPLICA` | 0.0037 |
| `az-mixed-healthy-steady` | `NONE_STEADY_STATE` | `NONE_STEADY_STATE` | `NONE_STEADY_STATE` | 0.0025 |
