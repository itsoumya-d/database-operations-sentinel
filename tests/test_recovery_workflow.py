from __future__ import annotations

import json
from pathlib import Path
import pytest

from sentinel.recovery_workflow import (
    DataStoreRecoveryPlan, DurableWorkflowSpec, RecoveryWorkflowError,
    load_recovery_manifest, main, run_durable_recovery_step, verify_backup_and_recovery_plan,
)

VALID_SHA = "a" * 64


def _store(**overrides: object) -> DataStoreRecoveryPlan:
    base: dict[str, object] = {
        "store_id": "orders-pg-primary", "engine": "postgresql",
        "backup_uri": "s3://backups-prod/orders/2026-12-08.dump.zst",
        "checksum_sha256": VALID_SHA, "backup_age_hours": 1.5, "max_rpo_hours": 4.0,
        "restore_rto_seconds": 180, "max_rto_seconds": 300,
        "elastic_max_concurrency": 4, "restore_verified": True,
    }
    base.update(overrides)
    return DataStoreRecoveryPlan(**base)  # type: ignore[arg-type]


def _spec(**overrides: object) -> DurableWorkflowSpec:
    base: dict[str, object] = {
        "workflow_id": "wf-orders-failover-001", "stores": (_store(),),
        "proposed_by_agent": "sre-remediation-agent", "human_approved": True,
        "approver": "oncall-lead", "attempt_count": 1, "max_attempts": 3,
    }
    base.update(overrides)
    return DurableWorkflowSpec(**base)  # type: ignore[arg-type]


def test_normal_verified_recoverable() -> None:
    report = verify_backup_and_recovery_plan(_spec())
    assert report.ready is True and report.state == "VERIFIED_RECOVERABLE"
    assert report.stores_evaluated == 1 and report.findings == ()
    assert report.checks_passed == report.checks_total == 6


def test_empty_workflow_rejected() -> None:
    with pytest.raises(RecoveryWorkflowError, match="workflow_id"):
        verify_backup_and_recovery_plan(_spec(workflow_id="   "))
    with pytest.raises(RecoveryWorkflowError, match="stores"):
        verify_backup_and_recovery_plan(_spec(stores=()))


def test_malformed_manifest_and_bad_checksum(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(RecoveryWorkflowError, match="Invalid JSON"):
        load_recovery_manifest(bad_json)

    report = verify_backup_and_recovery_plan(_spec(stores=(_store(checksum_sha256="short"),)))
    assert report.ready is False and report.state == "BLOCKED"
    assert [f.code for f in report.findings] == ["INVALID_CHECKSUM"]


def test_boundary_rpo_rto_and_human_gate() -> None:
    awaiting = verify_backup_and_recovery_plan(
        _spec(stores=(_store(backup_age_hours=4.0, restore_rto_seconds=300),), human_approved=False, approver="")
    )
    assert awaiting.ready is False and awaiting.state == "AWAITING_HUMAN_APPROVAL"
    assert [f.code for f in awaiting.findings] == ["HUMAN_APPROVAL_REQUIRED"]

    stale = verify_backup_and_recovery_plan(
        _spec(stores=(_store(backup_age_hours=4.01, restore_rto_seconds=301, restore_verified=False),))
    )
    assert stale.state == "BLOCKED"
    assert {f.code for f in stale.findings} == {"RPO_EXCEEDED", "RESTORE_RTO_FAILED"}


def test_missing_manifest_file_raises_and_cli_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    missing = tmp_path / "does_not_exist.json"
    with pytest.raises(RecoveryWorkflowError, match="not found"):
        load_recovery_manifest(missing)
    assert main(["--manifest", str(missing)]) == 1
    assert "not found" in capsys.readouterr().err


def test_invariant_and_idempotent_ledger_retry(tmp_path: Path) -> None:
    spec = _spec(stores=(_store(), _store(store_id="sessions-redis", engine="redis", elastic_max_concurrency=0)))
    ledger = tmp_path / "ledger.jsonl"
    first = run_durable_recovery_step(spec, ledger_path=ledger)
    second = run_durable_recovery_step(spec, ledger_path=ledger)
    assert first.checks_passed + len(first.findings) == first.checks_total == 10
    assert first == second
    lines = ledger.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["workflow_digest"] == first.workflow_digest


def test_cli_exit_codes_approval_override(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "workflow_id": "wf-ecs-cutover", "proposed_by_agent": "infra-agent",
        "human_approved": False, "approver": "", "attempt_count": 1, "max_attempts": 3,
        "stores": [{
            "store_id": "core-pg", "engine": "postgresql", "backup_uri": "s3://backups/core.dump",
            "checksum_sha256": VALID_SHA, "backup_age_hours": 1.0, "max_rpo_hours": 4.0,
            "restore_rto_seconds": 120, "max_rto_seconds": 300,
            "elastic_max_concurrency": 2, "restore_verified": True,
        }],
    }), encoding="utf-8")
    assert main(["--manifest", str(manifest)]) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "AWAITING_HUMAN_APPROVAL"

    ledger = tmp_path / "cli_ledger.jsonl"
    assert main(["--manifest", str(manifest), "--approve", "--approver", "sre-oncall", "--ledger", str(ledger)]) == 0
    ok_out = json.loads(capsys.readouterr().out)
    assert ok_out["state"] == "VERIFIED_RECOVERABLE" and ok_out["approver"] == "sre-oncall"
    assert ledger.exists()
