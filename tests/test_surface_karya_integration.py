"""Integration tests for the public-contract surface-karya adapter."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER_PATH = ROOT / "integrations" / "surface-karya" / "adapter.py"
FIXTURE_PATH = ROOT / "integrations" / "surface-karya" / "fixtures" / "verify_fixture.json"

spec = importlib.util.spec_from_file_location("surface_karya_adapter", ADAPTER_PATH)
assert spec is not None and spec.loader is not None
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


def test_fixture_gates_unverified_payload_and_evaluates_verified_clusters() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    summary = adapter.summarize(adapter.evaluate_verified_proposals(payload["proposals"]))

    assert summary["proposals_in"] == 3
    assert summary["evaluated"] == 2
    assert summary["blocked_unverified"] == 1

    by_id = {item["cluster_id"]: item for item in summary["results"]}
    assert by_id["pg-eu-west-steady"]["recommendation"] == "NONE_STEADY_STATE"
    assert by_id["pg-eu-west-promote"]["recommendation"] == "PROMOTE_REPLICA"
    assert by_id["pg-eu-west-promote"]["recommended_target_node_id"] == "pg-standby-02"
    assert by_id["pg-eu-west-unverified"]["recommendation"] == "BLOCKED_UNVERIFIED_AGENT_PAYLOAD"
    assert by_id["pg-eu-west-unverified"]["verified"] is False


def test_verify_via_cli_parses_stdout_and_blocks_nonzero_exit() -> None:
    ok_json = json.dumps({"passed": True, "score": 95, "violations": []})
    verdict = adapter.verify_via_cli(
        [sys.executable, "-c", f"print({ok_json!r})"],
        "dummy.json",
    )
    assert verdict["passed"] is True
    assert verdict["score"] == 95.0

    with pytest.raises(adapter.SurfaceKaryaAdapterError, match="boom"):
        adapter.verify_via_cli(
            [sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(2)"],
            "dummy.json",
        )


def test_invalid_verification_schema_raises_adapter_error() -> None:
    with pytest.raises(adapter.SurfaceKaryaAdapterError):
        adapter.evaluate_verified_proposals([{"cluster_id": "pg-bad", "verification": {"score": 150}}])

    with pytest.raises(adapter.SurfaceKaryaAdapterError):
        adapter.evaluate_verified_proposals([{"cluster_id": "pg-missing"}])
