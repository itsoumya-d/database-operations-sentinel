---
name: db-ops-sentinel
description: Run database provisioning preflight, release SLA gates, ELT quality conservation, and human-approved durable backup recovery checks via database-operations-sentinel without reading source modules.
---

# database-operations-sentinel Agent Skill

## When to use

Use this skill from Claude Code, Codex, or Cursor whenever you need to verify a database change, validate PostgreSQL or SQL Server high-availability readiness and GDPR/residency policies (`packs/<country>/rules.json`), gate warehouse ELT/SLA metrics, or inspect a durable backup recovery plan before cutover, without writing custom glue scripts or modifying files without operator approval.

## Steps

1. Confirm evaluator dependencies and core readiness suites pass locally (read-only):
   - Command: `python3 -m pytest -q tests/test_promise_preflight.py tests/test_recovery_workflow.py`
   - Good result: Exits `0` with all preflight and recovery unit tests passing and zero skipped assertions.

2. Validate declarative database promise manifest readiness across storage, EU/DE residency, HA quorum, RPO lag, TLS/encryption, and secret redaction (read-only):
   - Command: `python3 -m sentinel.promise_preflight --manifest skills/db-ops-sentinel/fixtures/promise_manifest.json`
   - Good result: Exits `0` and prints JSON containing `"ready": true`, `"checks_passed": 6`, and `"checks_total": 6` (exit `2` blocks non-compliant manifests; exit `1` flags malformed JSON).

3. Verify multi-service release latency ceilings, error budgets, destructive migration approvals, and raw-secret checks (read-only):
   - Command: `python3 -m sentinel.service_sla_gate`
   - Good result: Exits `0` and prints `solution_sla_eval: baseline=4/12 (0.3333) -> gated=12/12 (1.0)`.

4. Verify warehouse ELT row-conservation and duplicate/corruption rejection guarantees (read-only):
   - Command: `python3 -m sentinel.elt_quality_gate --eval`
   - Good result: Exits `0` and prints JSON containing `"rows_in": 1000`, `"rows_out": 850`, `"rows_rejected": 150`, and `"corrupted_after": 0`.

5. Run durable backup and restore readiness verification in read-only dry-run mode before writing any ledger file:
   - Command: `python3 -m sentinel.recovery_workflow --manifest skills/db-ops-sentinel/fixtures/recovery_manifest.json`
   - Good result: On unapproved manifests (`"human_approved": false`), exits `2` and prints `"state": "AWAITING_HUMAN_APPROVAL"` with `"checks_passed": 5` and zero files modified on disk; if already pre-approved, exits `0` with `"state": "VERIFIED_RECOVERABLE"`.

6. **Stop for human approval first** (file-modifying step): Present the Step 5 JSON report (`workflow_digest`, `checks_passed`, `findings`) to the operator and wait for explicit approval and approver ID before appending the idempotent JSONL ledger:
   - Command: `python3 -m sentinel.recovery_workflow --manifest skills/db-ops-sentinel/fixtures/recovery_manifest.json --approve --approver sre-oncall --ledger /tmp/recovery_ledger.jsonl`
   - Good result: Exits `0` with `"ready": true` and `"state": "VERIFIED_RECOVERABLE"`, appending exactly one unique record keyed by `workflow_digest` to the ledger (re-running is idempotent).
