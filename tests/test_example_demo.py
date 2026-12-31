"""Smoke test verifying examples/failover_and_compliance_demo.py runs end to end."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_PATH = REPO_ROOT / "examples" / "failover_and_compliance_demo.py"


def test_failover_and_compliance_demo_runs_and_matches_contract() -> None:
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_PATH)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["failover_recommendation"] == "PROMOTE_REPLICA"
    assert data["promoted_target"] == "pg-standby-01"
    assert data["de_controls_passed_compliant"] == data["de_controls_total"]
    assert data["de_controls_passed_non_compliant"] < data["de_controls_total"]
    assert data["repair_score_before"] < 100
    assert data["repair_score_after"] == 100
    assert data["repair_passed"] is True
