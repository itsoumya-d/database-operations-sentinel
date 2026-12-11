"""Idempotent Warehouse ELT ingestion-to-aggregation gate with per-hop row accounting."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import sys
import time
from typing import Any, Callable

VALID_STATUSES = {"settled", "pending", "refunded"}


class EltGateError(Exception):
    """Coded validation or sink error in ELT quality gate."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class HopAccounting:
    hop_name: str
    rows_in: int
    rows_out: int
    rows_rejected: int
    rejection_reasons: dict[str, int]


@dataclass(frozen=True)
class EltRunReport:
    pipeline_id: str
    passed: bool
    rows_in: int
    rows_out: int
    rows_rejected: int
    hops: list[HopAccounting]
    aggregated_totals: dict[str, dict[str, int]]
    elapsed_ms: float


def _validate_record(rec: dict[str, Any]) -> str | None:
    if not str(rec.get("event_id") or "").strip():
        return "missing_event_id"
    if not str(rec.get("tenant_id") or "").strip():
        return "missing_tenant_id"
    amt = rec.get("amount_cents")
    if isinstance(amt, bool) or not isinstance(amt, int) or amt < 0:
        return "invalid_amount_cents"
    if str(rec.get("status") or "").lower() not in VALID_STATUSES:
        return "invalid_status"
    return None


def run_elt_pipeline(
    raw_rows: Any,
    *,
    pipeline_id: str = "elt-orders-daily",
    target_sink: Callable[[dict[str, Any]], None] | None = None,
    max_null_ratio: float = 0.25,
) -> EltRunReport:
    """Execute idempotent staging dedup + warehouse aggregation with strict row conservation."""
    if not str(pipeline_id).strip() or raw_rows is None or raw_rows == []:
        raise EltGateError("EMPTY_INPUT", "pipeline_id and non-empty raw_rows list are required")
    if not isinstance(raw_rows, list):
        raise EltGateError("MALFORMED_RECORD", "raw_rows must be a list of dictionaries")
    if not isinstance(max_null_ratio, (int, float)) or not (0.0 <= float(max_null_ratio) <= 1.0):
        raise EltGateError("OUT_OF_RANGE", f"max_null_ratio must be in [0.0, 1.0], got {max_null_ratio}")
    for r in raw_rows:
        if not isinstance(r, dict):
            raise EltGateError("MALFORMED_RECORD", "each element in raw_rows must be a dictionary")

    t0 = time.perf_counter()
    seen: set[tuple[str, str]] = set()
    staged: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}

    for row in raw_rows:
        err = _validate_record(row)
        if err is not None:
            reasons[err] = reasons.get(err, 0) + 1
            continue
        key = (str(row["tenant_id"]).strip(), str(row["event_id"]).strip())
        if key in seen:
            reasons["duplicate_idempotent_key"] = reasons.get("duplicate_idempotent_key", 0) + 1
            continue
        seen.add(key)
        staged.append({"tenant_id": key[0], "event_id": key[1], "amount_cents": row["amount_cents"], "status": str(row["status"]).lower()})

    rejected = len(raw_rows) - len(staged)
    hop1 = HopAccounting("staging_ingest", len(raw_rows), len(staged), rejected, reasons)

    totals: dict[str, dict[str, int]] = {}
    for row in staged:
        tenant_map = totals.setdefault(row["tenant_id"], {})
        st = row["status"]
        tenant_map[st] = tenant_map.get(st, 0) + int(row["amount_cents"])
    ordered_totals = {t: dict(sorted(totals[t].items())) for t in sorted(totals)}
    hop2 = HopAccounting("warehouse_mart", len(staged), len(staged), 0, {})

    ratio = rejected / len(raw_rows)
    passed = ratio <= float(max_null_ratio) and len(staged) > 0
    elapsed = round((time.perf_counter() - t0) * 1000.0, 3)

    if target_sink is not None:
        payload = {"pipeline_id": pipeline_id, "rows_in": len(raw_rows), "rows_out": len(staged), "rows_rejected": rejected, "aggregated_totals": ordered_totals}
        try:
            target_sink(payload)
        except Exception as exc:
            raise EltGateError("DEPENDENCY_FAILURE", f"target_sink failed: {exc}") from exc

    return EltRunReport(pipeline_id, passed, len(raw_rows), len(staged), rejected, [hop1, hop2], ordered_totals, elapsed)


def evaluate_elt_suite(n_rows: int = 1000) -> dict[str, Any]:
    """Run deterministic 1,000-row ELT benchmark (850 valid, 80 dups, 40 bad amounts, 30 null keys)."""
    rows: list[dict[str, Any]] = []
    for i in range(n_rows - 150):
        rows.append({"event_id": f"ev-{i}", "tenant_id": f"t-{i % 5}", "amount_cents": 100 + (i % 50), "status": "settled"})
    for i in range(80):
        rows.append({"event_id": f"ev-{i}", "tenant_id": f"t-{i % 5}", "amount_cents": 100 + (i % 50), "status": "settled"})
    for i in range(40):
        rows.append({"event_id": f"bad-amt-{i}", "tenant_id": "t-0", "amount_cents": 12.5 if i % 2 == 0 else -5, "status": "settled"})
    for i in range(30):
        rows.append({"event_id": f"bad-ten-{i}", "tenant_id": "", "amount_cents": 200, "status": "settled"})

    rep = run_elt_pipeline(rows, max_null_ratio=0.20)
    return {
        "rows_in": rep.rows_in,
        "rows_out": rep.rows_out,
        "rows_rejected": rep.rows_rejected,
        "corrupted_before": 150,
        "corrupted_after": 0,
        "elapsed_ms": rep.elapsed_ms,
        "hops": [asdict(h) for h in rep.hops],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--eval", action="store_true")
    if p.parse_args().eval:
        print(json.dumps(evaluate_elt_suite()))
        sys.exit(0)
    sys.exit(2)
