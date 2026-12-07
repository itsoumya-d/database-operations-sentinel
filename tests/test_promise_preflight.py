"""Tests for declarative platform database promise readiness preflight checks."""

from __future__ import annotations

import json
from pathlib import Path
import pytest

from sentinel.promise_preflight import (
    PromisePreflightError,
    PromiseRequest,
    evaluate_promise_preflight,
    load_promise_manifest,
    main,
)


def _req(**overrides: object) -> PromiseRequest:
    base = dict(
        promise_id="orders-pg-prod", engine="postgresql", environment="prod",
        country="gb", region="eu-west-2", storage_gb=100, ha_replicas=2,
        max_rpo_seconds=1.5, tls_enabled=True, encryption_at_rest=True,
        fencing_enabled=True, labels={"team": "payments"},
    )
    base.update(overrides)
    return PromiseRequest(**base)  # type: ignore[arg-type]


def test_normal_prod_promise_passes_preflight() -> None:
    res = evaluate_promise_preflight(_req())
    assert res.ready is True and res.exit_code == 0
    assert res.checks_passed == res.checks_total == 6
    assert res.findings == ()


def test_empty_input_raises_clear_validation_error() -> None:
    with pytest.raises(PromisePreflightError, match="promise_id"):
        evaluate_promise_preflight(_req(promise_id="  ", environment="dev", country="default", fencing_enabled=False))


def test_malformed_manifest_json_and_types_rejected(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(PromisePreflightError, match="Malformed"):
        load_promise_manifest(bad_json)
    wrong_type = tmp_path / "wrong.json"
    wrong_type.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
    with pytest.raises(PromisePreflightError, match="JSON object"):
        load_promise_manifest(wrong_type)


def test_boundary_storage_and_prod_ha_thresholds() -> None:
    assert evaluate_promise_preflight(_req(country="default", storage_gb=10, ha_replicas=1, max_rpo_seconds=5.0)).ready is True
    blocked = evaluate_promise_preflight(_req(country="default", storage_gb=9, ha_replicas=0, fencing_enabled=False))
    assert blocked.ready is False and blocked.exit_code == 2
    ids = {f.control_id for f in blocked.findings}
    assert {"storage_minimum", "prod_ha_quorum"} <= ids


def test_missing_file_and_unknown_country_dependency_fail_clearly(tmp_path: Path) -> None:
    with pytest.raises(PromisePreflightError, match="not found"):
        load_promise_manifest(tmp_path / "missing-promise.json")
    res = evaluate_promise_preflight(_req(engine="mssql", country="zz", region="eu-west-1"))
    assert res.ready is False
    assert any(f.control_id == "country_pack_governance" and "Unknown country" in f.reason for f in res.findings)


def test_invariant_secret_redaction_and_check_conservation(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    leaked = "sk_live_SUPER_SECRET_TOKEN_987654"
    manifest = tmp_path / "leaky.json"
    manifest.write_text(json.dumps({
        "promise_id": "checkout-db", "engine": "postgresql", "environment": "prod",
        "country": "gb", "region": "us-east-1", "storage_gb": 50, "ha_replicas": 1,
        "max_rpo_seconds": 1.0, "tls_enabled": True, "encryption_at_rest": True,
        "fencing_enabled": True, "labels": {"api_token": leaked},
    }), encoding="utf-8")
    rc = main(["--manifest", str(manifest)])
    captured = capsys.readouterr().out
    assert rc == 2 and leaked not in captured and "[REDACTED]" in captured
    payload = json.loads(captured)
    assert payload["checks_passed"] + len(payload["findings"]) == payload["checks_total"]


def test_cli_one_command_end_to_end_ready_zero_exit(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    manifest = tmp_path / "valid.json"
    manifest.write_text(json.dumps({
        "promise_id": "ledger-pg-01", "engine": "postgresql", "environment": "prod",
        "country": "de", "region": "eu-central-1", "storage_gb": 100, "ha_replicas": 2,
        "max_rpo_seconds": 1.0, "tls_enabled": True, "encryption_at_rest": True, "fencing_enabled": True,
    }), encoding="utf-8")
    rc = main(["--manifest", str(manifest)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ready"] is True and out["checks_passed"] == out["checks_total"]
