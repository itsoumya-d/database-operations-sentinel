"""End-to-end tests for the agent skill workflow and bundled fixture manifests."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_MD = REPO_ROOT / "skills" / "db-ops-sentinel" / "SKILL.md"
PROMISE_FIXTURE = REPO_ROOT / "skills" / "db-ops-sentinel" / "fixtures" / "promise_manifest.json"
RECOVERY_FIXTURE = REPO_ROOT / "skills" / "db-ops-sentinel" / "fixtures" / "recovery_manifest.json"


def _run_cmd(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=REPO_ROOT, capture_output=True, text=True, check=False)


def test_skill_markdown_structure() -> None:
    """Verify SKILL.md defines when-to-use prose, 5+ numbered steps, exact commands, and approval stop gate."""
    assert SKILL_MD.is_file(), f"Missing {SKILL_MD}"
    text = SKILL_MD.read_text(encoding="utf-8")
    assert "When to use" in text or "when to use" in text.lower()
    steps = re.findall(r"(?m)^\d+\.\s+.+", text)
    assert len(steps) >= 5, f"Expected at least 5 numbered steps, found {len(steps)}"
    for expected_module in (
        "sentinel.promise_preflight",
        "sentinel.service_sla_gate",
        "sentinel.elt_quality_gate",
        "sentinel.recovery_workflow",
    ):
        assert expected_module in text, f"Missing module command {expected_module} in SKILL.md"
    lowered = text.lower()
    assert "approval" in lowered and ("stop" in lowered or "wait for" in lowered)


def test_skill_end_to_end_fixture_workflow(tmp_path: Path) -> None:
    """Execute the documented skill steps against bundled fixtures end to end."""
    assert PROMISE_FIXTURE.is_file(), f"Missing fixture {PROMISE_FIXTURE}"
    assert RECOVERY_FIXTURE.is_file(), f"Missing fixture {RECOVERY_FIXTURE}"

    # Step 1: confirm baseline evaluator unit tests pass.
    r1 = _run_cmd([sys.executable, "-m", "pytest", "-q", "tests/test_promise_preflight.py", "tests/test_recovery_workflow.py"])
    assert r1.returncode == 0, r1.stdout + r1.stderr

    # Step 2: run provisioning promise preflight (read-only).
    r2 = _run_cmd([sys.executable, "-m", "sentinel.promise_preflight", "--manifest", str(PROMISE_FIXTURE)])
    assert r2.returncode == 0, r2.stdout + r2.stderr
    p2 = json.loads(r2.stdout)
    assert p2["ready"] is True and p2["checks_passed"] == p2["checks_total"] == 6

    # Step 3: run multi-service release SLA gate.
    r3 = _run_cmd([sys.executable, "-m", "sentinel.service_sla_gate"])
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert "gated=12/12 (1.0)" in r3.stdout

    # Step 4: run ELT ingestion-to-warehouse quality conservation gate.
    r4 = _run_cmd([sys.executable, "-m", "sentinel.elt_quality_gate", "--eval"])
    assert r4.returncode == 0, r4.stdout + r4.stderr
    p4 = json.loads(r4.stdout)
    assert p4["rows_in"] == 1000 and p4["corrupted_after"] == 0

    # Step 5: run recovery preflight read-only -> stops at AWAITING_HUMAN_APPROVAL (exit 2).
    ledger_path = tmp_path / "recovery_ledger.jsonl"
    r5 = _run_cmd([sys.executable, "-m", "sentinel.recovery_workflow", "--manifest", str(RECOVERY_FIXTURE)])
    assert r5.returncode == 2, r5.stdout + r5.stderr
    p5 = json.loads(r5.stdout)
    assert p5["ready"] is False and p5["state"] == "AWAITING_HUMAN_APPROVAL"
    assert not ledger_path.exists()

    # Step 6: execute approved ledger append twice -> idempotent single JSONL record.
    for _ in range(2):
        r6 = _run_cmd([
            sys.executable, "-m", "sentinel.recovery_workflow",
            "--manifest", str(RECOVERY_FIXTURE),
            "--approve", "--approver", "sre-oncall",
            "--ledger", str(ledger_path),
        ])
        assert r6.returncode == 0, r6.stdout + r6.stderr
        p6 = json.loads(r6.stdout)
        assert p6["ready"] is True and p6["state"] == "VERIFIED_RECOVERABLE"
    rows = [line for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1


def test_skill_rejects_missing_or_corrupt_fixtures(tmp_path: Path) -> None:
    """Verify invalid/blocked manifests fail with non-zero CI exit codes."""
    missing = _run_cmd([sys.executable, "-m", "sentinel.promise_preflight", "--manifest", str(tmp_path / "absent.json")])
    assert missing.returncode == 1

    corrupt_file = tmp_path / "corrupt.json"
    corrupt_file.write_text("{bad-json", encoding="utf-8")
    corrupt = _run_cmd([sys.executable, "-m", "sentinel.promise_preflight", "--manifest", str(corrupt_file)])
    assert corrupt.returncode == 1

    blocked_data = json.loads(PROMISE_FIXTURE.read_text(encoding="utf-8"))
    blocked_data["storage_gb"] = 1
    blocked_file = tmp_path / "blocked.json"
    blocked_file.write_text(json.dumps(blocked_data), encoding="utf-8")
    blocked = _run_cmd([sys.executable, "-m", "sentinel.promise_preflight", "--manifest", str(blocked_file)])
    assert blocked.returncode == 2
    assert json.loads(blocked.stdout)["ready"] is False
