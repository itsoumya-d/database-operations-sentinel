from __future__ import annotations

import json
import subprocess
import sys
import pytest

from sentinel import EltGateError, evaluate_elt_suite, run_elt_pipeline


def _rows():
    return [
        {"event_id": "e1", "tenant_id": "t1", "amount_cents": 1500, "status": "settled"},
        {"event_id": "e1", "tenant_id": "t1", "amount_cents": 1500, "status": "settled"},  # dup
        {"event_id": "e2", "tenant_id": "t1", "amount_cents": 2500, "status": "refunded"},
        {"event_id": "e3", "tenant_id": "t2", "amount_cents": -10, "status": "settled"},  # neg
        {"event_id": "e4", "tenant_id": "t2", "amount_cents": 19.99, "status": "settled"},  # float
    ]


def test_1_normal_case_dedups_and_aggregates_with_exact_hop_accounting():
    rep = run_elt_pipeline(_rows(), max_null_ratio=0.70)
    assert rep.rows_in == 5
    assert rep.rows_out == 2
    assert rep.rows_rejected == 3
    assert rep.rows_in == rep.rows_out + rep.rows_rejected
    assert rep.aggregated_totals["t1"]["settled"] == 1500
    assert rep.aggregated_totals["t1"]["refunded"] == 2500
    assert rep.passed is True


def test_2_empty_input_raises_empty_input():
    for bad in (None, []):
        with pytest.raises(EltGateError) as exc:
            run_elt_pipeline(bad)
        assert exc.value.code == "EMPTY_INPUT"
    with pytest.raises(EltGateError) as exc2:
        run_elt_pipeline(_rows(), pipeline_id="  ")
    assert exc2.value.code == "EMPTY_INPUT"


def test_3_malformed_input_raises_malformed_record():
    with pytest.raises(EltGateError) as e1:
        run_elt_pipeline("not-a-list")
    assert e1.value.code == "MALFORMED_RECORD"
    with pytest.raises(EltGateError) as e2:
        run_elt_pipeline([123])  # type: ignore[list-item]
    assert e2.value.code == "MALFORMED_RECORD"


def test_4_boundary_values_rejection_ratio_and_out_of_range():
    ok = run_elt_pipeline(
        [
            {"event_id": "e1", "tenant_id": "t1", "amount_cents": 100, "status": "settled"},
            {"event_id": "e2", "tenant_id": "", "amount_cents": 100, "status": "settled"},
        ],
        max_null_ratio=0.50,
    )
    assert ok.passed is True

    over = run_elt_pipeline(
        [
            {"event_id": "e1", "tenant_id": "t1", "amount_cents": 100, "status": "settled"},
            {"event_id": "e2", "tenant_id": "", "amount_cents": 100, "status": "settled"},
        ],
        max_null_ratio=0.49,
    )
    assert over.passed is False

    with pytest.raises(EltGateError) as exc:
        run_elt_pipeline(_rows(), max_null_ratio=1.1)
    assert exc.value.code == "OUT_OF_RANGE"


def test_5_dependency_failure_target_sink_wraps_error():
    def broken_sink(_payload: dict) -> None:
        raise TimeoutError("warehouse connection timed out")

    with pytest.raises(EltGateError) as exc:
        run_elt_pipeline(_rows()[:1], target_sink=broken_sink)
    assert exc.value.code == "DEPENDENCY_FAILURE"
    assert isinstance(exc.value.__cause__, TimeoutError)


def test_6_property_idempotent_row_accounting_and_cli_eval():
    r1 = run_elt_pipeline(_rows(), max_null_ratio=0.70)
    r2 = run_elt_pipeline(_rows(), max_null_ratio=0.70)
    assert r1.aggregated_totals == r2.aggregated_totals
    for hop in r1.hops:
        assert hop.rows_in == hop.rows_out + hop.rows_rejected

    summary = evaluate_elt_suite()
    assert summary["rows_in"] == 1000
    assert summary["rows_out"] == 850
    assert summary["rows_rejected"] == 150
    assert summary["rows_in"] == summary["rows_out"] + summary["rows_rejected"]
    assert summary["corrupted_before"] == 150
    assert summary["corrupted_after"] == 0

    proc = subprocess.run([sys.executable, "-m", "sentinel.elt_quality_gate", "--eval"], capture_output=True, text=True, check=True)
    parsed = json.loads(proc.stdout)
    assert parsed["rows_out"] == 850
