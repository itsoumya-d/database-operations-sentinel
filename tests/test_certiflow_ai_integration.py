"""Integration tests for the public-contract certiflow-ai adapter."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
ADAPTER_PATH = ROOT / "integrations" / "certiflow-ai" / "adapter.py"
EXAMPLE_PATH = ROOT / "integrations" / "certiflow-ai" / "example.py"
FIXTURE_PATH = ROOT / "integrations" / "certiflow-ai" / "fixtures" / "mssql_certiflow_fixture.json"

_SPEC = importlib.util.spec_from_file_location("certiflow_ai_adapter", ADAPTER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_ADAPTER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_ADAPTER)

CertiFlowAdapterError = _ADAPTER.CertiFlowAdapterError
invoke_certiflow_cli = _ADAPTER.invoke_certiflow_cli
run_compliance_export = _ADAPTER.run_compliance_export
validate_certiflow_manifest = _ADAPTER.validate_certiflow_manifest


def test_end_to_end_fixture_exports_all_valid_mssql_decisions() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    summary = run_compliance_export(payload)

    assert summary["total_clusters"] == 6
    assert summary["exported_count"] == 5
    assert summary["rejected_count"] == 1
    assert summary["manifest_verified"] is True
    assert summary["recommendations"] == {
        "sql-payroll-steady": "NONE_STEADY_STATE",
        "sql-payroll-promote": "PROMOTE_REPLICA",
        "azure-sql-lag-blocked": "BLOCKED_REPLICA_LAG_EXCEEDED",
        "sql-no-quorum": "BLOCKED_INSUFFICIENT_QUORUM",
        "sql-primary-saturated": "DEGRADED_MANUAL_REVIEW_REQUIRED",
    }


def test_example_cli_exit_zero_and_json_summary() -> None:
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_PATH)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["exported_count"] == 5
    assert summary["rejected_count"] == 1
    assert summary["manifest_verified"] is True


def test_empty_clusters_raises_adapter_error() -> None:
    with pytest.raises(CertiFlowAdapterError, match="non-empty"):
        run_compliance_export({"clusters": []})


def test_validate_certiflow_manifest_accepts_valid_and_rejects_bad_contracts() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    valid_manifest = payload["sample_manifest"]
    checked = validate_certiflow_manifest(valid_manifest, expected_count=5)
    assert checked["valid"] is True

    bad_version = {**valid_manifest, "version": 2}
    with pytest.raises(CertiFlowAdapterError, match="version"):
        validate_certiflow_manifest(bad_version)

    bad_algo = {**valid_manifest, "algorithm": "MD5"}
    with pytest.raises(CertiFlowAdapterError, match="algorithm"):
        validate_certiflow_manifest(bad_algo)

    bad_root = {**valid_manifest, "root": "not-a-digest"}
    with pytest.raises(CertiFlowAdapterError, match="root"):
        validate_certiflow_manifest(bad_root)

    bad_size = {**valid_manifest, "size": 99}
    with pytest.raises(CertiFlowAdapterError, match="size mismatch"):
        validate_certiflow_manifest(bad_size)

    dup_records = [valid_manifest["records"][0], valid_manifest["records"][0]]
    with pytest.raises(CertiFlowAdapterError, match="Duplicate"):
        validate_certiflow_manifest({**valid_manifest, "size": 2, "records": dup_records})


def test_evidence_records_sorted_and_match_certiflow_base_schema() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    summary = run_compliance_export(payload)
    records = summary["records"]

    timestamps = [(rec["uploadedAt"], rec["id"]) for rec in records]
    assert timestamps == sorted(timestamps)
    required = {"id", "controlId", "framework", "type", "uploadedAt", "uploadedBy"}
    for rec in records:
        assert required.issubset(rec.keys())


def test_subprocess_cli_bridge_invokes_command_and_verifies_manifest() -> None:
    stub = (
        "import hashlib, json, sys; "
        "data = json.load(sys.stdin)['records']; "
        "recs = [{'id': r['id'], 'recordHash': hashlib.sha256(r['id'].encode()).hexdigest()} for r in data]; "
        "root = hashlib.sha256(''.join(x['recordHash'] for x in recs).encode()).hexdigest(); "
        "print(json.dumps({'version': 1, 'algorithm': 'SHA-256', 'root': root, "
        "'size': len(recs), 'generatedAt': '2026-12-28T02:00:00Z', 'records': recs}))"
    )
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    summary = run_compliance_export(payload, cli_command=[sys.executable, "-c", stub])
    assert summary["manifest_verified"] is True
    assert summary["manifest_summary"]["size"] == 5


def test_subprocess_cli_failure_and_bad_json_raise_adapter_error() -> None:
    with pytest.raises(CertiFlowAdapterError, match="exited 3"):
        invoke_certiflow_cli(
            [{"id": "a"}],
            cli_command=[sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(3)"],
        )
    with pytest.raises(CertiFlowAdapterError, match="invalid JSON"):
        invoke_certiflow_cli(
            [{"id": "a"}],
            cli_command=[sys.executable, "-c", "print('not-json')"],
        )
