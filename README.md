# database-operations-sentinel

[![CI](https://github.com/itsoumya-d/database-operations-sentinel/actions/workflows/ci.yml/badge.svg)](https://github.com/itsoumya-d/database-operations-sentinel/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)
![Rust](https://img.shields.io/badge/rust-native%20core-orange)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**What it does:** Replication lag telemetry parser, connection-pool/deadlock/WAL saturation detector, automated failover policy engine (PostgreSQL & SQL Server / Azure SQL), multi-country compliance packs, and a Rust native gate core (`rust/evaluate_verified_proposals`).

**Numbers it moves (verified locally & CI run [`52217003953`](https://github.com/itsoumya-d/database-operations-sentinel/actions/runs/52217003953)):**
- **Failover policy benchmark (`python3 -m bench.run_benchmark`):** naive baseline **`6 / 12` -> `12 / 12` (`100.0%`)** controls passed (`p50 = 0.0049 ms`, `p95 = 0.3290 ms`)
- **Test suites:** **`226 passed`** in `11.13s` (`python3 -m pytest -q`) + **`8 passed`** in Rust (`1` parity + `7` unit tests)

**How to run it:**

```bash
pip install pytest
pytest -v
python3 -m bench.run_benchmark
(cd rust && cargo test --all)
```

---

## Overview

In mission-critical transactional platforms running PostgreSQL and SQL Server (including Always On Availability Groups / Azure SQL), maintaining high availability requires strict operational safeguards:
1. **Replication Lag & Data Loss Prevention**: Prohibiting failover to asynchronous or high-latency replicas where data loss (RPO violations) would occur.
2. **Split-Brain Elimination**: Requiring verified replica quorum before permitting automatic promotion.
3. **Saturation & Degradation Detection**: Tracking connection pool exhaustion, transaction log space (`DBCC SQLPERF` / WAL), and deadlock frequency before failover is triggered.

`database-operations-sentinel` provides structured telemetry parsers and deterministic failover governance evaluators across PostgreSQL and SQL Server estates.

## Architecture

```text
       [Database Telemetry DMV Collectors]
           │                         │
  (PostgreSQL pg_stat_*)    (SQL Server HADR / sys.dm_*)
           │                         │
           ▼                         ▼
   [PostgresTelemetryParser] [MSSQLTelemetryParser]
                     │
                     ▼
          [FailoverEvaluator] ◄── [FailoverPolicy (SLOs)]
                     │
      ┌──────────────┴──────────────┐
      ▼                             ▼
[ClusterHealthReport]    [Automated Action]
 - Steady State           - Promote Best Standby
 - Primary Saturated      - Block Promotion (Lag SLA Breach)
 - Primary Unreachable    - Block Promotion (Quorum Lost)
```

## Quick Start

### Installation

```bash
git clone https://github.com/itsoumya-d/database-operations-sentinel.git
cd database-operations-sentinel
python -m pip install -e ".[dev]"
```

### Running Tests

```bash
pytest -v
```

### Example Usage

```python
from sentinel.config import FailoverPolicy
from sentinel.engine import DatabaseEngineType, NodeRole, NodeTelemetry, SyncState
from sentinel.evaluator import FailoverEvaluator
from sentinel.reporter import format_health_report_markdown

# Define operational thresholds
policy = FailoverPolicy(
    max_replication_lag_seconds=2.0,
    max_connection_utilization_pct=85.0,
    min_healthy_replicas=1,
)

evaluator = FailoverEvaluator(policy)

# Simulated primary outage with standby replicas
standby1 = NodeTelemetry(
    node_id="pg-standby-01",
    engine=DatabaseEngineType.POSTGRESQL,
    role=NodeRole.STANDBY,
    is_alive=True,
    sync_state=SyncState.SYNCHRONIZED,
    replication_lag_seconds=0.02,
)

report = evaluator.evaluate_cluster(
    cluster_id="pg-cluster-prod",
    engine=DatabaseEngineType.POSTGRESQL,
    primary=None,  # Primary down
    replicas=[standby1],
)

print(format_health_report_markdown(report))
```

## Features

- **Multi-Engine Telemetry Normalization**: Unified `NodeTelemetry` format across PostgreSQL `pg_stat_replication` and SQL Server `sys.dm_hadr_database_replica_states`.
- **Configurable Governance Policies**: Custom maximum replication lag, connection utilization thresholds, log space limits, and quorum requirements.
- **Failover Safety Circuit-Breakers**: Blocks unsafe promotions if replica lag violates strict recovery point objectives (RPO).
- **Diagnostics Reporting**: Structured JSON and Markdown serialization for integration with PagerDuty, Alertmanager, or SRE dashboards.
- **Fencing Token & Lease Governance**: Monotonic write lease tokens with quorum consensus verification preventing split-brain writes during failover.

## Control, Power & Diagnostics Safety Evaluator

`sentinel.control_diagnostics` validates per-device bus telemetry frames against voltage (`21.6–26.4 V` default), current, thermal, control-loop jitter, heartbeat age, and fault-code envelopes, returning deterministic fail-closed verdicts (`OK`, `FAULT`, or `ESTOP`).

```bash
python3 -m sentinel.control_diagnostics --eval
```

Measured across the 12-case deterministic suite (`tests/test_control_diagnostics.py`, `7/7` passing):
- Before (fault-code-only check `not frame.fault_codes`): **`6 / 12`** cases classified accurately.
- After (`evaluate_control_frame` / `evaluate_control_bus`): **`12 / 12`** cases classified accurately (`0.09 ms`).

Limits: evaluates caller-supplied telemetry frames and injected `source_loader` callbacks offline without live CAN/EtherCAT/serial hardware drivers.

## `surface-karya` Integration

`integrations/surface-karya/` consumes public JSON verification verdicts from [`surface-karya`](https://github.com/itsoumya-d/surface-karya) (CLI stdout or fixtures — zero copied code), blocks unverified agent payloads (`BLOCKED_UNVERIFIED_AGENT_PAYLOAD`), and passes verified cluster proposals to `FailoverEvaluator`.
Run end to end: `python3 integrations/surface-karya/example.py` (tested by `pytest tests/test_surface_karya_integration.py`).

## Fencing Token Coordinator

To eliminate split-brain write conflicts when a partitioned primary recovers after failover, `FencingLeaseCoordinator` issues strictly increasing monotonic lease tokens:

- **Monotonic Terms:** Every promotion increments the cluster term and token ID. Older primaries attempting writes with stale tokens are rejected.
- **Quorum Verification:** Lease acquisition and renewals require majority quorum confirmations across witness nodes.
- **Preemption & Revocation:** Orderly step-down revokes leases; failover promotions preempt older holder tokens immediately.

### Example Usage

```python
from sentinel.fencing import FencingLeaseCoordinator

coordinator = FencingLeaseCoordinator(cluster_id="pg-prod", min_quorum_nodes=2)

# New primary candidate acquires lease with quorum confirmation
token = coordinator.acquire_lease(
    candidate_node_id="pg-node-1",
    quorum_nodes=["witness-1", "replica-2"],
    lease_duration_seconds=30.0,
)

# Storage layer validates token before accepting write operations
assert coordinator.validate_token(token) is True
```

### Operational Invariants
- Tokens are immutable and tied to the active term. Lease validation requires both term matching and unexpired epoch duration.

## CMDB Asset Governance, IPAM Reconciliation, and DNS Endpoint Management

The `sentinel.cmdb_ipam` module reconciles database infrastructure assets, IPAM allocations, and DNS routing records to prevent address collisions and orphaned endpoints.

### Capabilities
- **Bi-Directional Reconciliation**: Audits CMDB database records against IPAM subnet allocations and DNS A-records.
- **Drift & Collision Detection**: Flags duplicate IP assignments (`IP_COLLISION`), unregistered IPAM allocations, and DNS routing mismatches.
- **Orphaned Route Pruning**: Identifies active DNS records mapped to decommissioned assets (`ORPHANED_DNS`).
- **Automated Endpoint Provisioning**: Allocates sequential IPAM leases and DNS records across cluster nodes.

### Example Usage

```python
from sentinel.cmdb_ipam import (
    InfrastructureReconciler,
    CMDBDatabaseAsset,
    AssetEnvironment,
    AssetStatus,
    IPAMAllocation,
    DNSMapping,
)

reconciler = InfrastructureReconciler(cluster_name="prod-db-cluster")

# Provision cluster endpoints automatically
nodes = [("pg-node-01", "pg-prim", "postgresql"), ("pg-node-02", "pg-rep", "postgresql")]
provisioned = reconciler.provision_cluster_endpoints(
    nodes,
    base_subnet_cidr="10.10.0.0/24",
    gateway_ip="10.10.0.1",
    domain_suffix="db.internal",
)

# Reconcile infrastructure state
findings = reconciler.reconcile_infrastructure()
assert len(findings) == 0
```

### Limits
- DNS and IPAM entries are modeled logically in-memory; live synchronization with Route53, Infoblox, or NetBox requires external adapters.

## Verify & Repair Loop

`sentinel.verify_repair` scores serialized `ClusterHealthReport` JSON payloads (`0–100`) using `sentinel/rubric.json` (pass threshold: `80`), deterministically repairs mechanical formatting or clamping defects across at most `3` rounds, emits a JSONL audit ledger, and surfaces human-only semantic issues under `reported_issues` without guessing.

| Rubric Check | Weight | Repairable | Scope |
|:---|:---:|:---:|:---|
| `timestamp_utc_iso` | 15 | Mechanical | Trim and normalize ISO-8601 UTC timestamps |
| `engine_canonical_enum` | 15 | Mechanical | Normalize `postgresql`, `sql_server`, `azure_sql` casing |
| `primary_fields_present` | 15 | Mechanical | Default omitted booleans and coerce string flags |
| `replicas_metrics_in_range` | 20 | Mechanical | Clamp utilization/log `[0, 100]` and lag `>= 0` |
| `cluster_identity_present` | 15 | Human-only | Non-empty `cluster_id` and `governance.rationale` |
| `governance_target_consistency` | 20 | Human-only | `PROMOTE_REPLICA` target exists and is alive |

### Before / After Example

```python
from sentinel import repair_output

broken = {
    "cluster_id": "pg-prod-01",
    "engine": "POSTGRESQL",
    "timestamp_iso": "2026-12-01T10:00:00",
    "primary": {"node_id": "pg-prim-1", "is_alive": "false"},
    "governance": {"recommendation": "NONE_STEADY_STATE", "recommended_target_node_id": None, "rationale": "Steady state."},
    "replicas_evaluated": [{"node_id": "pg-rep-1", "role": "REPLICA", "is_alive": True, "sync_state": "SYNCHRONIZED", "replication_lag_seconds": -0.5, "connection_utilization_pct": 120.0, "transaction_log_used_pct": 10.0}],
}

result = repair_output(broken)
# result.score_before == 35 -> result.score_after == 100 (passed=True, rounds=1)
```

### Limits
- Non-mechanical faults (empty `cluster_id`, missing `governance.rationale`, or dead `PROMOTE_REPLICA` target) are never invented and remain flagged in `reported_issues`.

## Country Packs (`packs/`)

Operational defaults and jurisdiction-specific database governance rules live as data under `packs/<country>/rules.json` (tracked in `sources.lock.json`, rules as of `2026-12-12`). Selecting `country` is always explicit (`FailoverPolicy.from_country(country)` or `evaluate_country_compliance(country, state)`); unknown codes raise `CountryPackError`.

| Country | Pack Path | Rules Covered | Checked On |
|:---|:---|:---|:---|
| `default` | `packs/default/rules.json` | Operational HA lag, pool, log bounds | 2026-12-03 |
| `nz` (New Zealand) | `packs/nz/rules.json` | Privacy Act 2020 IPP 5 (72h breach notice), IPP 9, IPP 12, IRD 7-year record keeping | 2026-12-03 |
| `gb` (United Kingdom) | `packs/gb/rules.json` | UK GDPR Security Principle (f), 72h ICO breach notice, Storage limitation, Restricted transfers, HMRC 6-year accounting records | 2026-12-06 |
| `de` (Germany) | `packs/de/rules.json` | EU GDPR Art. 32/33/5/45-46 (security, 72h breach notice, storage limitation, third-country transfers), BDSG § 38 (20-staff / DPIA DPO rule), AO § 147 (10y/8y/6y retention & EU storage) | 2026-12-06 |
| `sg` (Singapore) | `packs/sg/rules.json` | PDPA Protection, Data Breach Notification (3 calendar days / >= 500 individuals or significant harm), Retention Limitation, Transfer Limitation, and IRAS 5-year YA tax record keeping | 2026-12-08 |
| `in` (India) | `packs/in/rules.json` | DPDP Act 2023 s.8(5)/(7) & s.16 (security safeguards, processor erasure, restricted transfers), CERT-In 70B Directions (6h incident report, 180d India logs, NIC/NPL NTP sync), RBI payment data localisation & 24h return | 2026-12-09 |
| `nl` (Netherlands) | `packs/nl/rules.json` | AVG/GDPR Art. 32/33/5/45-46 (security, 72h AP breach SLA + internal breach register, storage limitation, third-country transfers), AP DPIA (GEB) & prior consultation (Art. 35/36), RVO/Tax Administration business record retention (7y base, 10y immovable property / EU OSS Union scheme, digital files + programs accessible) | 2026-12-12 |

Measured with `pytest -v tests/test_country_pack_gb.py`:
- Before (`packs/gb/rules.json` absent): `0 / 5` UK controls verified (`CountryPackError: Unknown country pack 'gb'`).
- After: `5 / 5` tests passing verifying all `5 / 5` UK statutory/operational clauses against official `ico.org.uk` and `gov.uk` sources (`0.07s`).

Measured with `pytest -v tests/test_country_pack_de.py`:
- Before (`packs/de/rules.json` absent): `0 / 6` DE controls verified (`CountryPackError: Unknown country pack 'de'`; `6 failed in 0.09s`).
- After: `6 / 6` tests passing verifying all `6 / 6` German statutory/operational clauses against official `eur-lex.europa.eu` and `gesetze-im-internet.de` sources (`0.05s`).

Measured with `pytest -v tests/test_country_pack_sg.py`:
- Before (`packs/sg/rules.json` absent): `0 / 12` Singapore eval cases passing (`13 failed, 1 passed in 0.12s`, `CountryPackError: Unknown country pack 'sg'`).
- After: `12 / 12` fixed Singapore eval cases passing (`14 passed in 0.04s`) verifying PDPA and IRAS obligations against official `pdpc.gov.sg` and `iras.gov.sg` sources.

Measured with `pytest -v tests/test_country_pack_in.py`:
- Before (`packs/in/rules.json` absent): `0 / 12` India eval cases passing (`13 failed, 1 passed in 1.80s`, `CountryPackError: Unknown country pack 'in'`).
- After: `12 / 12` fixed India eval cases passing (`14 passed in 0.20s`) verifying DPDP Act 2023, CERT-In 70B Directions, and RBI storage rules against official `meity.gov.in`, `cert-in.org.in`, and `rbi.org.in` sources.

Measured with `pytest -v tests/test_country_pack_nl.py`:
- Before (`packs/nl/rules.json` absent): `0 / 12` Netherlands eval cases passing (`13 failed in 0.17s`, `CountryPackError: Unknown country pack 'nl'`).
- After: `12 / 12` fixed Netherlands eval cases passing (`13 passed in 0.06s`) verifying AVG/GDPR, Autoriteit Persoonsgegevens breach-register & DPIA rules, and RVO/Tax Administration 7y/10y digital retention rules against official `autoriteitpersoonsgegevens.nl`, `business.gov.nl`, and `eur-lex.europa.eu` sources.

### Not covered yet
- NZISM Chapter 6 (event monitoring details) and Chapter 21 (data management controls), plus sector codes such as the Health Information Privacy Code 2020.
- UK Privacy and Electronic Communications Regulations (PECR) cookie/telemetry consent rules, DPA 2018 Part 3 law-enforcement rules, and FCA/PRA sector retention rules.
- Germany: GoBD procedural documentation audits (BMF administrative circular), BSI IT-Grundschutz C5/SYS database hardening controls, and sectoral KWG/VAG financial 10-year booking-voucher overrides.
- Singapore: MAS Notice 626/TRM Guidelines for financial institutions, Healthcare Services Act clinical retention rules, and ASEAN Model Contractual Clauses / DPO contact publication workflows.
- India: DPDP Rules 2025 operational sub-thresholds/registration forms, CGST Act Section 36 (72-month tax record keeping) & Income-tax Act Section 44AA / Rule 6F retention schedules, and SEBI/IRDAI sectoral localisation directives.
- Netherlands: Police Data Act (*Wet politiegegevens*, Wpg) and Judicial Data and Criminal Records Act (*Wjsg*) law-enforcement regimes, sectoral UAVG exemptions (medical/financial), DNB/AFM financial ICT resilience rules, and local Tax Office digitization agreements.

Not legal or tax advice - check the official source.

## Time-Series Capacity & Saturation Forecasting

`sentinel.capacity_forecast` (`forecast_cluster_capacity`, `load_forecast_samples`) ingests bounded windows (`max_samples`) of PostgreSQL connection-pool and WAL telemetry, rejects silent (`None`), late (out-of-order), and out-of-range (`NaN`/`Inf`/`<0`/`>100`) readings with sample conservation (`total = accepted + rejected`), computes saturation ETA (`hours_to_saturation`), and emits actionable remediation steps.

Measured on 7 failure and invariant test cases (`pytest -v tests/test_capacity_forecast.py`):
- Naive unguarded average: `0 / 7` silent/late/garbage/boundary failure cases caught.
- `forecast_cluster_capacity`: `7 / 7` tests passing (`100%` fault rejection and saturation ETA verification).

### Runnable Example
```python
from sentinel import ForecastPolicy, TelemetrySample, forecast_cluster_capacity

samples = [
    TelemetrySample("pg-prim-1", 0.0, 50.0, 40.0),
    TelemetrySample("pg-prim-1", 3600.0, 60.0, 44.0),
    TelemetrySample("pg-prim-1", 7200.0, 70.0, 48.0),
]
rep = forecast_cluster_capacity("pg-prod", samples, ForecastPolicy(max_connection_pct=85.0))
print(rep.risk_level, rep.hours_to_saturation, rep.recommended_action)
```

### Limits
- Models single-variable linear trend projection per stream in memory rather than seasonal ARIMA or automated Terraform autoscaling execution.

## Platform Promise & Readiness Preflight

`sentinel.promise_preflight` (`evaluate_promise_preflight`, `load_promise_manifest`, `python3 -m sentinel.promise_preflight`) validates declarative database service manifests before provisioning across 6 controls: minimum storage bounds, country-pack residency (`packs/<country>/rules.json`), production HA quorum and fencing, policy RPO lag ceiling, TLS/at-rest encryption, and secret-label redaction with CI exit codes (`0` ready, `2` blocked, `1` bad manifest).

Measured from a clean repo:
- Before: manual multi-module checks across `country_pack` and `FailoverPolicy` (`0` single-command manifest contract gates).
- After (`python3 -m sentinel.promise_preflight --manifest req.json`): `1` command, `0.095s`, `6 / 6` readiness controls verified (`7 / 7` tests passing in `pytest -v tests/test_promise_preflight.py`).

### Runnable Example
```bash
python3 -m sentinel.promise_preflight --manifest req.json
```

```python
from sentinel import PromiseRequest, evaluate_promise_preflight

res = evaluate_promise_preflight(
    PromiseRequest(
        promise_id="payments-pg-01", engine="postgresql", environment="prod",
        country="gb", region="eu-west-2", storage_gb=100, ha_replicas=2,
        max_rpo_seconds=1.0, tls_enabled=True, encryption_at_rest=True, fencing_enabled=True,
    )
)
print(res.ready, res.exit_code, f"{res.checks_passed}/{res.checks_total}")
```

### Limits
- Evaluates declarative JSON manifest fields statically rather than polling live cloud IAM or cluster admission webhooks.

## Durable Recovery Workflow & Human-Gated Preflight

`sentinel.recovery_workflow` (`verify_backup_and_recovery_plan`, `run_durable_recovery_step`, `load_recovery_manifest`, `python3 -m sentinel.recovery_workflow`) verifies idempotent, Temporal-style durable remediation steps for multi-store backups and tested restores before cutover: SHA-256 checksum format, backup RPO freshness (`backup_age_hours <= max_rpo_hours`), tested restore drill RTO (`restore_verified` & `restore_rto_seconds <= max_rto_seconds`), retry/elastic-concurrency bounds, and a mandatory human-in-the-loop approval gate (`AWAITING_HUMAN_APPROVAL` exit `2` -> `--approve --approver <id>` -> `VERIFIED_RECOVERABLE` exit `0`) logged idempotently by `workflow_digest` to JSONL.

Measured from a clean repo:
- Before (`sentinel.recovery_workflow` absent): `0 / 7` recovery-workflow tests passing (`ModuleNotFoundError`).
- After: `7 / 7` tests passing (`95 / 95` total suite in `0.25s`), and a two-step CLI evaluation (`rc=2` awaiting approval -> `rc=0` approved across `6 / 6` checks, `2` idempotent ledger rows) completes in `4.43 ms`.

### Runnable Example
```bash
python3 -m sentinel.recovery_workflow --manifest wf.json --approve --approver sre-oncall --ledger ledger.jsonl
```

### Limits
- Verifies declarative backup, restore-drill, and approval manifests with deterministic JSONL idempotency locally rather than connecting to a live Temporal cluster or running live `pg_restore`/snapshot jobs.

## How it stays current

- **What is watched**: Every statutory `source_url` listed in `sources.lock.json` across `nz` (`privacy.org.nz`, `ird.govt.nz`), `gb` (`ico.org.uk`, `gov.uk`), `de` (`eur-lex.europa.eu`, `gesetze-im-internet.de`), `sg` (`pdpc.gov.sg`, `iras.gov.sg`), and `in` (`meity.gov.in`, `cert-in.org.in`, `rbi.org.in`).
- **When it runs**: Daily at `02:15 UTC` via `.github/workflows/watch.yml` (`schedule` + `workflow_dispatch`), or locally via `python scripts/watch.py`. Transient HTTP/network errors are caught and listed in the job summary while exiting `0` so the daily watch never goes red.
- **Runtime freshness check**: `RuntimeSettings` (`SENTINEL_COUNTRY`, `SENTINEL_TIMEZONE`, defaulting to the active system timezone) and `check_pack_freshness` / `evaluate_country_compliance` compare `packs/<country>/rules.json` (`checked_on`) against `watch/latest.json` and warn when rules trail a recorded upstream source change.
- **Human approval**: The automation never edits `packs/*/rules.json` or evaluators automatically; when source hashes change, it records line diffs under `watch/<country>/<YYYY-MM-DD>.json` and opens a `Source changed: <what>` issue for human review.

Measured with `pytest -v tests/test_watch.py`:
- Before (`scripts/watch.py` and `RuntimeSettings` absent): `0 / 8` source-watch refusal and freshness tests passing (`ImportError`, `1 error in 0.09s`).
- After: `8 / 8` offline tests passing (refusal/error-safety cases verified first, followed by single-line diff detection and stale-rule warning checks).

## Integration with surface-karya

Together, `database-operations-sentinel` and `surface-karya` gate Generative UI database-governance cards on jurisdictional compliance (`gb`, `de`) and replication-lag failover checks via public Python API (`10 / 10` fixture cases matched, `100 / 100` UI verification score).
Run from `surface-karya`: `python3 integrations/database-operations-sentinel/run_example.py --sentinel-dir /path/to/database-operations-sentinel`

## Integration with syncforge

Together, `database-operations-sentinel` and `syncforge` gate offline-queued database change manifests across CRDT peers on EU/DE residency, RPO lag, HA fencing, and secret hygiene via `python3 -m sentinel.promise_preflight` (`5 / 5` manifests governed: `3` approved, `2` quarantined, `peerBConverged: true`).
Run from `syncforge`: `node integrations/database-operations-sentinel/example.mjs --sentinel-dir /path/to/database-operations-sentinel`

## Integration with cloud-workspace-preflight

Together, `database-operations-sentinel` and [`cloud-workspace-preflight`](https://github.com/itsoumya-d/cloud-workspace-preflight) combine PostgreSQL HA/RPO/residency release promise gating (`python3 -m sentinel.promise_preflight`) with Terraform/Kubernetes/AWS infrastructure preflight checks (`audit_gitops_infra`) into one fail-closed release gate.
Run from `cloud-workspace-preflight`: `python3 integrations/database-operations-sentinel/run_example.py --sentinel-dir /path/to/database-operations-sentinel` (`2 / 2` release fixtures matched in `126.73 ms`, `6 / 6` pytest tests passing).

## First-Responder Telemetry Triage & On-Call Rotation

`sentinel.oncall_responder` (`OnCallIncidentCoordinator`, `OnCallRotation`, `TelemetryReading`, `evaluate_responder_suite`) triages silent heartbeats, delayed or out-of-order streams, and non-finite/out-of-range readings inside a bounded incident queue (`max_queue_size`), dispatching actionable severity alerts (`SILENT_NODE`, `LATE_READING`, `GARBAGE_READING`, `SATURATION_BREACH`) via the primary/secondary rotation while wrapping pager failures cleanly (`OncallTriageError("NOTIFIER_FAILED", ...)`).

```bash
pytest -v tests/test_oncall_responder.py
```

Measured on the 12-case telemetry failure suite (`evaluate_responder_suite`):
- Baseline (unguarded healthy-only path): **3 / 12** failure scenarios handled cleanly.
- Guarded (`OnCallIncidentCoordinator`): **12 / 12** scenarios handled (`SILENT_NODE`, `LATE_READING`, `GARBAGE_READING`, `SATURATION_BREACH`) with `len(queue) <= max_queue_size` (`6 / 6` pytest cases passing).

### Limits
- Evaluates deterministic telemetry events, queue bounds, and callback dispatch in memory rather than dialing a live PagerDuty or Opsgenie API daemon.

## Multi-Service Solution SLA & Migration Gate

`sentinel.service_sla_gate` (`evaluate_solution_release`, `evaluate_solution_sla_suite`) validates multi-service releases against per-service p99 latency ceilings, error-rate budgets, human-approved destructive database migrations, and raw-secret leak checks (`python3 -m sentinel.service_sla_gate`).

Measured on the fixed 12-case release suite (`pytest -v tests/test_service_sla_gate.py`):
- Baseline (unguarded pass-through): **5 / 12** (`0.4167`)
- Guarded (`evaluate_solution_release`): **12 / 12** (`1.0000`) across `LATENCY_SLA_BREACH`, `ERROR_BUDGET_BREACH`, `UNAPPROVED_DESTRUCTIVE_MIGRATION`, and `RAW_SECRET_LEAK_DETECTED` (`7 / 7` pytest cases passing).

### Release Gate Limits
- Evaluates synchronous `probe_fetcher` snapshots in memory without connecting directly to live Kubernetes ingress controllers or database migration runners.

## Database Targets & Capability Matrix

`sentinel.targets` defines a shared `DataStoreTarget` protocol (`sentinel/targets/base.py`) across multiple storage engines on the same evaluation core (`PostgreSQL` via unchanged `PostgresTelemetryParser`, plus `MongoDB` replica sets via `sentinel/targets/mongodb.py`).

| Target (`DatabaseEngineType`) | Primary Telemetry | Replica Lag (`s`) | Connection % | Cache Hit % | WAL / Log % | Deadlocks | Sync Commit Flag |
|---|---|---|---|---|---|---|---|
| `postgresql` (`PostgresTarget`) | `pg_stat_activity` / `pg_stat_database` | Yes | Yes | Yes | Yes | Yes | Yes |
| `mongodb` (`MongoDBTarget`) | `serverStatus` / `wiredTiger.cache` | Yes (`optimeDate` delta) | Yes (`connections`) | Yes | No (omitted, `0.0`) | No (omitted, `0`) | No (lag-derived) |

Measured on `pytest -v tests/test_targets_conformance.py` and `run_target_batch(DatabaseEngineType.MONGODB, rows)` (`N = 100` rows: `95` valid, `5` malformed):
- Before (`sentinel.targets` absent): `0 / 10` conformance tests passing (`ModuleNotFoundError`).
- After (`MongoDBTarget` + `PostgresTarget`): `10 / 10` parameterized conformance tests passing in `0.11 s`; batch accounting `rows_in = 100`, `rows_out = 95`, `rows_rejected = 5` (`rows_in = rows_out + rows_rejected`) in `0.169 ms`.

### Runnable MongoDB Example

```python
from sentinel.config import FailoverPolicy
from sentinel.engine import DatabaseEngineType
from sentinel.evaluator import FailoverEvaluator
from sentinel.targets import get_target

mongo = get_target(DatabaseEngineType.MONGODB)
replica = mongo.parse_replica_telemetry(
    "mongo-sec-01",
    {
        "stateStr": "SECONDARY",
        "health": 1,
        "optimeDate": "2026-12-11T06:00:00Z",
        "primaryOptimeDate": "2026-12-11T06:00:00Z",
        "connection_utilization_pct": 12.0,
    },
)
report = FailoverEvaluator(FailoverPolicy()).evaluate_cluster(
    cluster_id="mongo-rs0",
    engine=DatabaseEngineType.MONGODB,
    primary=None,
    replicas=[replica],
)
print(report.recommendation.value, report.recommended_target_node_id)
```

### Target Adapter Limits
- Parses normalized `serverStatus` and `replSetGetStatus` documents in memory rather than opening live `pymongo` TCP connections directly.

## Graph Database Proof-of-Value Controls

`evaluate_graph_pov_controls` (`sentinel/graph_pov_controls.py`) validates 8 BFSI graph database Proof-of-Value governance controls — least-privilege role, PII label masking, bounded traversal depth + `LIMIT`, indexed match keys (`p95 <= 120 ms`), replica lag `<= 5.0s` / quorum `>= 2`, immutable audit sink, cross-region cloud backup, and measured ROI latency vs baseline — writing a human-readable JSON evidence report with clause source, failure reason (`why`), and `remediation` for every check.

```python
from sentinel import evaluate_graph_pov_controls

report = evaluate_graph_pov_controls(spec, evidence_out="pov_evidence.json")
print(report.controls_passed, "/", report.controls_total)
```

Measured with `python3 -m sentinel.graph_pov_controls --eval` across 6 BFSI PoV specs (`48` total controls in scope): naive 2-check baseline **`12 / 48` controls checked (`2/8` per spec)** -> **`48 / 48` controls checked (`8/8` per spec)**, `6 / 6` tests in `tests/test_graph_pov_controls.py`.

### Limits
- Validates PoV query specs, schema index metadata, and injected `telemetry_probe` callbacks in memory rather than opening live Bolt/Cypher database connections directly.

## Warehouse ELT Ingestion-to-Aggregation Quality Gate

`run_elt_pipeline` (`sentinel/elt_quality_gate.py`) runs idempotent staging deduplication and integer minor-unit aggregation across ingestion (`staging_ingest`) and warehouse aggregation (`warehouse_mart`) with exact per-hop row conservation (`rows_in = rows_out + rows_rejected`).

```python
from sentinel import run_elt_pipeline

report = run_elt_pipeline(rows, max_null_ratio=0.20)
print(report.rows_in, "=", report.rows_out, "+", report.rows_rejected)
```

Measured with `python3 -m sentinel.elt_quality_gate --eval` on `N = 1,000` synthetic warehouse rows (`850` clean, `80` duplicate replays, `40` negative/float amounts, `30` missing tenants): unguarded baseline passes all `1,000` rows (`150` corrupted/duplicate rows leaked) -> guarded **`rows_in = 1000 = 850 out + 150 rejected`** (`0` corrupted rows leaked, idempotent on repeat runs), `6 / 6` tests in `tests/test_elt_quality_gate.py`.

### Limits
- Processes supplied event batches in memory and invokes injected `target_sink` callbacks rather than opening direct Snowflake or Airflow database connections inside unit tests.

## Medallion Lakehouse, Catalog Governance & Cost Gate

`run_medallion_gate` (`sentinel/medallion_lakehouse_gate.py`) validates bronze-to-silver-to-gold lakehouse pipelines across pricing, underwriting, claims, and policy domains: integer minor-unit amount enforcement, idempotent `(domain, record_id)` deduplication, salted SHA-256 PII masking, partition small-file compaction and compute cost checks, and per-hop row conservation (`rows_in = rows_out + rows_rejected`).

```bash
python3 -m sentinel.medallion_lakehouse_gate --eval
```

Measured with `python3 -m sentinel.medallion_lakehouse_gate --eval` on `N = 1,000` synthetic records (`860` valid, `70` duplicates, `40` invalid/boolean amounts, `30` missing IDs): unguarded baseline passes `1,000` (`140` corrupted/duplicate rows leaked) -> guarded **`rows_in = 1000 = 860 out + 140 rejected`** (`0` leaked rows, `6.041 ms`), `6 / 6` tests in `tests/test_medallion_lakehouse_gate.py`.

### Limits
- Validates domain batches, catalog role labels, and compaction/cost counters in memory via injected `gold_sink` callbacks rather than connecting directly to remote Databricks, Unity Catalog, or Azure Monitor endpoints.

## Facility & Liquid-Cooling EFMS Control Telemetry Gate

`EfmsControllerMonitor` (`sentinel/efms_control_gate.py`) evaluates facility power distribution (`power`), liquid cooling loops (`coolant_temp_c`, `flow_lpm`), and intake air (`air_temp_c`) against closed-loop safety policies: flagging silent devices (`DEVICE_SILENT`), stale telemetry (`STALE_TELEMETRY`), NaN/Inf or out-of-range register values (`GARBAGE_READING`), issuing closed-loop remediation actions (`increase_pump_and_valve_flow`, `rebalance_pdu_feed`), and storing recent points in a fixed-size `deque(maxlen=max_history)` ring buffer.

```bash
python3 -m sentinel.efms_control_gate --eval
```

Measured with `python3 -m sentinel.efms_control_gate --eval` across 6 silent, late, and garbage telemetry fault cases: unguarded baseline **`0 / 6` failure cases handled** -> **`6 / 6` failure cases handled (`history_bounded: true`)**, `6 / 6` tests in `tests/test_efms_control_gate.py`.

### Limits
- Evaluates normalized `SensorPointReading` batches and injected `ControllerProbe` callbacks in memory rather than opening live Modbus TCP or CAN bus sockets inside unit tests.

## Use it from an agent

Run this skill from Claude Code, Codex, or Cursor using the existing repository CLI checks:

```bash
git clone https://github.com/itsoumya-d/database-operations-sentinel.git
cd database-operations-sentinel
mkdir -p ~/.claude/skills && cp -r skills/db-ops-sentinel ~/.claude/skills/db-ops-sentinel
```

First prompt to give: `Use the db-ops-sentinel skill to validate skills/db-ops-sentinel/fixtures/promise_manifest.json and verify skills/db-ops-sentinel/fixtures/recovery_manifest.json; stop before approving any file changes.`

Measured workflow readiness from a clean clone (Node/Python CI `pytest -v`):
- Before (`skills/db-ops-sentinel/` absent): `0 / 6` agent-runnable fixture workflow steps; running `python3 -m sentinel.promise_preflight` without user-authored manifests fails exit `2` in `0.097 s`.
- After (`skills/db-ops-sentinel/SKILL.md` + fixtures + `tests/test_agent_skill.py`): `6 / 6` ordered workflow steps verified end-to-end with deterministic CI exit codes and approval-gated ledger writes (`pytest tests/test_agent_skill.py`).

## Hybrid RAG Retrieval & Security Gate (`sentinel/rag_retrieval_gate.py`)

`evaluate_rag_pipeline(...)` applies tenant/ACL filtering, prompt-injection screening, deterministic reciprocal-rank fusion (RRF) over lexical and tag rankings, and optional `retriever_probe` latency SLA gating with zero external runtime dependencies.

```bash
python3 -m sentinel.rag_retrieval_gate && pytest tests/test_rag_retrieval_gate.py -v
```

Measured on the 12-case fixed evaluation suite: naive keyword retrieval scores **4 / 12** -> `evaluate_rag_pipeline` scores **12 / 12** (`7 / 7` tests passing). Limits: lexical/tag scoring and in-memory filtering only; does not call live vector databases or embedding APIs.

## External Organization & Scope Isolation Gate

After this, internal ops tools and partner portals can enforce deny-by-default tenant isolation across organizations, verified SSO state, roles, and explicit scopes with `evaluate_tenant_access` (`sentinel/tenant_scope_gate.py`) in one command while redacting secret tokens in audit logs.

```python
from sentinel import PrincipalIdentity, ResourceRequest, RolePolicy, evaluate_tenant_access

policies = {"vendor_operator": RolePolicy("vendor_operator", ("intake:write", "batch:read"))}
principal = PrincipalIdentity("usr-1", "org-alpha", "vendor_operator", ("intake:write",), sso_verified=True)
decision = evaluate_tenant_access(principal, ResourceRequest("org-alpha", "intake_batch", "b-7", "intake:write"), policies)
print(decision.allowed, decision.reason)
```

Measured with `python3 -m sentinel.tenant_scope_gate --eval` and `pytest tests/test_tenant_scope_gate.py -v`: naive authenticated-user baseline catches **0 / 6 refusals** -> `evaluate_tenant_access` catches **6 / 6 refusals** (cross-org access, unverified SSO, missing scope, unknown role, wildcard scope, revoked directory membership) while allowing **2 / 2** valid scoped requests (`7 / 7` tests in `0.04s`).

### Limits
- Validates principal claims, role policy maps, and optional injected `DirectoryProbe` callbacks in memory rather than authenticating live WorkOS/OIDC JWTs or enforcing SQL row-level security directly inside unit tests.

## Cross-Repo Runbook Gate (`aeo_geo`)

`integrations/aeo_geo/adapter.py` calls [`aeo_geo`](https://github.com/itsoumya-d/aeo_geo)'s public `POST /api/crawl-site` contract (or reads a matching fixture JSON) and runs the crawled runbooks through `sentinel.rag_retrieval_gate` to block cross-tenant, missing-scope, and prompt-injection pages before ranking.
Run end to end from a clean clone (`0` automated bridge before -> `1` command after, exit `0` when SLA holds): `python3 integrations/aeo_geo/example.py`.

## Measured Failover Benchmark (`bench/run_benchmark.py`)

`python3 -m bench.run_benchmark --out-dir results` compares a naive primary-up/promote-first-alive baseline against `FailoverEvaluator` across 12 PostgreSQL, SQL Server, and Azure SQL scenarios (writing machine-readable outputs to `results/benchmark.json` and `results/latest.md`).

| Metric | Naive Baseline | FailoverEvaluator |
| --- | --- | --- |
| Failover & safety controls passed | 6 / 12 | 12 / 12 (100.0%) |
| Median decision latency (p50) | - | 0.0049 ms |
| p95 decision latency | - | 0.3290 ms |

## CUJ / SLI / SLO Onboarding & Alert-Noise Triage (`sentinel/cuj_slo_monitor.py`)

`onboard_cuj_monitors(...)` and `triage_alert_stream(...)` enforce explicit telemetry units (`pct`, `ms`, `s`), fail-closed `telemetry_fetcher` handling, SLO/latency/time-to-detection (TTD) onboarding gates, and deterministic alert deduplication by `(cuj_id, signal_name)` while rejecting unredacted secret patterns.

```bash
python3 -m sentinel.cuj_slo_monitor && pytest tests/test_cuj_slo_monitor.py -v
```

Measured with `python3 -m sentinel.cuj_slo_monitor` and `pytest tests/test_cuj_slo_monitor.py -v`:
- Wrong or unit-less bad inputs refused before -> after: `0 / 12` (`baseline_refused: 0`) -> `12 / 12` (`guarded_refused: 12`, `6 / 6` pytest tests passing in `0.08s`).

### Limits
- Validates CUJ onboarding contracts, explicit telemetry units, and injected probe callbacks in memory without querying live Prometheus, Datadog, or PagerDuty APIs.

## Hybrid Fleet Reconciliation & Bounded Rollout Gate (`sentinel/fleet_reconciler.py`)

After this, platform engineers can validate, reconcile, and safely roll out desired state across AWS and on-prem edge server fleets with `python3 -m sentinel.fleet_reconciler --eval`.

```bash
python3 -m sentinel.fleet_reconciler --eval && pytest tests/test_fleet_reconciler.py -v
```

Measured with `python3 -m sentinel.fleet_reconciler --eval` and `pytest tests/test_fleet_reconciler.py -v`:
- Silent, clock-skewed, malformed, and burst-queue failure cases handled before -> after: `0 / 8` (`baseline_handled: 0`) -> `8 / 8` (`reconciler_handled: 8`, `unverified_rollouts_passed: 0`).

### Limits
- Evaluates cluster inventory snapshots and injected `inventory_probe` callbacks in memory; does not connect to live AWS APIs, Kubernetes controllers, or remote host agents.

## License
MIT License. Copyright (c) 2026 Soumya Debnath.

## Compliance Evidence Integration (`certiflow-ai`)

Together, `database-operations-sentinel` and `certiflow-ai` turn SQL Server / Azure SQL failover evaluations into `EvidenceManifestBase` records and verify the returned `LedgerManifest` contract (`integrations/certiflow-ai/adapter.py`) without copying `certiflow-ai` hashing code.
Run: `python3 integrations/certiflow-ai/example.py` (`pytest tests/test_certiflow_ai_integration.py -v`).
Measured on the 6-cluster fixture: `0/6` exported before -> `5/6` valid evidence records emitted, `1/6` malformed cluster rejected, `7/7` integration tests passing.

## Native core (Rust)

`rust/evaluate_verified_proposals` is the Rust version of `evaluate_verified_proposals` in `integrations/surface-karya/adapter.py`. It blocks unverified agent payloads and evaluates verified failover proposals against quorum, sync-state, saturation, and lag thresholds in safe standard-library Rust.

Why native: It runs without a Python runtime, forbids `unsafe` code, and surfaces contract errors via typed `Result` variants with zero panics.

Run its tests: `cd rust && cargo test --all`

Parity: the Rust code and the original give the same answer on all 12 cases of `fixtures/evaluate_verified_proposals.json`, which `scripts/native_fixtures.py` writes by running the original.

## Custody Signing Cluster Audit (`sentinel.key_custody_cluster_audit`)

After this, platform engineers can audit isolated hot/warm/cold signing clusters for dedicated node groups, HSM/KMS backing, private network isolation, zero Terraform drift, least-privilege IAM, audit logging, replica floors, quorum thresholds, and key rotation limits with one command:

```bash
python3 -m sentinel.key_custody_cluster_audit --eval && pytest -v tests/test_key_custody_cluster_audit.py
```

Measured on the 6-case fixed suite: replicas-only baseline **`2 / 6`** -> full audit **`6 / 6`** (`7 / 7` tests passing, zero external dependencies). Limits: audits declarative JSON manifests and injected `inventory_loader` callbacks offline without connecting to live Kubernetes APIs, AWS KMS/CloudHSM, or Terraform state backends.

## Runnable Example (`examples/failover_and_compliance_demo.py`)

Runs `FailoverEvaluator` (using `FailoverPolicy.from_country("de")`), evaluates all `de` compliance pack rules on compliant vs non-compliant state, and runs `repair_output` on a broken `ClusterHealthReport` payload:

```bash
python3 examples/failover_and_compliance_demo.py
```

Verified in CI on Python 3.10, 3.11, and 3.12 (`tests/test_example_demo.py`): `PROMOTE_REPLICA -> pg-standby-01`, compliant vs non-compliant control check delta, and report repair `35 -> 100`.

## Multi-Engine Target Adapters (`sentinel/targets/`)

Every database backend implements `DataStoreTarget` (`sentinel/targets/base.py`) and declares missing signals explicitly in `TARGET_CAPABILITIES`:

| Target | WAL/Log % | Deadlocks | Sync Commit Flag | Replica Lag (s) | Connection/Concurrency % | Cache Hit % |
| --- | :---: | :---: | :---: | :---: | :---: | :---: |
| `postgresql` (`PostgresTarget`) | Yes | Yes | Yes | Yes | Yes | Yes |
| `mongodb` (`MongoDBTarget`) | No | No | No | Yes | Yes | Yes |
| `snowflake` (`SnowflakeTarget`) | No | No | No | Yes | Yes | Yes |

```python
from sentinel.engine import DatabaseEngineType
from sentinel.targets import run_target_batch

summary = run_target_batch(
    DatabaseEngineType.SNOWFLAKE,
    [
        {"kind": "primary", "node_id": "sf-wh-01", "payload": {"state": "STARTED", "running_queries": 5, "max_concurrency_level": 20}},
        {"kind": "replica", "node_id": "sf-fg-01", "payload": {"phase_name": "COMPLETED", "lag_seconds": 0.0}},
    ],
)
print(summary["rows_in"], summary["rows_out"], summary["rows_rejected"])  # 2 2 0
```

Conformance suite (`pytest -v tests/test_targets_conformance.py`): `2 / 2` targets before -> **`3 / 3`** targets passing (`postgresql`, `mongodb`, `snowflake`), with strict `rows_in == rows_out + rows_rejected` conservation.
