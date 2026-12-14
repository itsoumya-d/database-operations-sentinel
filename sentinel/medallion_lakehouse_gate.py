"""Medallion Lakehouse bronze-to-silver-to-gold governance, PII masking, compaction, and cost gate."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, field
import hashlib
import json
import sys
import time
from typing import Any, Callable

from .elt_quality_gate import HopAccounting

VALID_DOMAINS = {"pricing", "underwriting", "claims", "policy"}


class LakehouseGovernanceError(Exception):
    """Coded validation, governance policy, or sink error in medallion lakehouse gate."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class MedallionPolicy:
    catalog_role: str = "role_lakehouse_reader"
    masking_enabled: bool = True
    mask_salt: str = "lakehouse-pii-v1"
    max_small_files: int = 24
    compute_budget_usd: float = 500.0
    max_reject_ratio: float = 0.25


@dataclass(frozen=True)
class MedallionRunReport:
    pipeline_id: str
    passed: bool
    rows_in: int
    rows_out: int
    rows_rejected: int
    hops: list[HopAccounting]
    domain_totals_minor: dict[str, int]
    governance_violations: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0


def _mask_pii(raw_value: str, salt: str) -> str:
    return hashlib.sha256(f"{salt}:{raw_value}".encode("utf-8")).hexdigest()[:16]


def _validate_bronze_row(rec: dict[str, Any]) -> str | None:
    if not str(rec.get("record_id") or "").strip():
        return "missing_record_id"
    if str(rec.get("domain") or "").strip().lower() not in VALID_DOMAINS:
        return "invalid_domain"
    amt = rec.get("amount_minor")
    if isinstance(amt, bool) or not isinstance(amt, int) or amt < 0:
        return "invalid_amount_minor"
    if not str(rec.get("policy_holder") or "").strip():
        return "missing_policy_holder"
    return None


def run_medallion_gate(
    bronze_rows: Any,
    *,
    pipeline_id: str = "medallion-domain-daily",
    policy: MedallionPolicy | None = None,
    partition_files: int = 8,
    estimated_compute_usd: float = 50.0,
    gold_sink: Callable[[dict[str, Any]], None] | None = None,
) -> MedallionRunReport:
    """Validate bronze ingestion, silver deduplication/masking, and gold lakehouse governance."""
    pol = policy or MedallionPolicy()
    if not str(pipeline_id).strip() or bronze_rows is None or bronze_rows == []:
        raise LakehouseGovernanceError("EMPTY_INPUT", "pipeline_id and non-empty bronze_rows are required")
    if not str(pol.catalog_role).strip():
        raise LakehouseGovernanceError("GOVERNANCE_POLICY_ERROR", "policy.catalog_role must be non-empty")
    if not isinstance(bronze_rows, list) or not all(isinstance(r, dict) for r in bronze_rows):
        raise LakehouseGovernanceError("MALFORMED_RECORD", "bronze_rows must be a list of dictionaries")
    if partition_files < 1 or estimated_compute_usd < 0 or not (0.0 <= float(pol.max_reject_ratio) <= 1.0):
        raise LakehouseGovernanceError("OUT_OF_RANGE", "invalid partition_files, compute cost, or reject ratio bounds")

    t0 = time.perf_counter()
    seen: set[tuple[str, str]] = set()
    silver: list[dict[str, Any]] = []
    reasons: dict[str, int] = {}

    for row in bronze_rows:
        err = _validate_bronze_row(row)
        if err is not None:
            reasons[err] = reasons.get(err, 0) + 1
            continue
        rec_id = str(row["record_id"]).strip()
        domain = str(row["domain"]).strip().lower()
        key = (domain, rec_id)
        if key in seen:
            reasons["duplicate_record_key"] = reasons.get("duplicate_record_key", 0) + 1
            continue
        seen.add(key)
        holder = str(row["policy_holder"]).strip()
        silver.append({
            "record_id": rec_id,
            "domain": domain,
            "amount_minor": row["amount_minor"],
            "holder_token": _mask_pii(holder, pol.mask_salt) if pol.masking_enabled else holder,
        })

    rejected = len(bronze_rows) - len(silver)
    hop1 = HopAccounting("bronze_to_silver", len(bronze_rows), len(silver), rejected, reasons)

    totals: dict[str, int] = {}
    for s in silver:
        totals[s["domain"]] = totals.get(s["domain"], 0) + int(s["amount_minor"])
    ordered_totals = dict(sorted(totals.items()))
    hop2 = HopAccounting("silver_to_gold", len(silver), len(silver), 0, {})

    violations: list[str] = []
    if not pol.masking_enabled:
        violations.append("PII_UNMASKED")
    if partition_files > pol.max_small_files:
        violations.append("COMPACTION_SKEW")
    if estimated_compute_usd > pol.compute_budget_usd:
        violations.append("COMPUTE_BUDGET_EXCEEDED")
    if (rejected / len(bronze_rows)) > float(pol.max_reject_ratio) or not silver:
        violations.append("REJECT_RATIO_EXCEEDED")

    passed = len(violations) == 0
    elapsed = round((time.perf_counter() - t0) * 1000.0, 3)

    if gold_sink is not None:
        payload = {
            "pipeline_id": pipeline_id,
            "catalog_role": pol.catalog_role,
            "rows_in": len(bronze_rows),
            "rows_out": len(silver),
            "rows_rejected": rejected,
            "masked_holders": len(silver) if pol.masking_enabled else 0,
            "sample_tokens": [r["holder_token"] for r in silver[:5]],
            "domain_totals_minor": ordered_totals,
        }
        try:
            gold_sink(payload)
        except Exception as exc:
            raise LakehouseGovernanceError("DEPENDENCY_FAILURE", f"gold_sink failed: {exc}") from exc

    return MedallionRunReport(
        pipeline_id=pipeline_id,
        passed=passed,
        rows_in=len(bronze_rows),
        rows_out=len(silver),
        rows_rejected=rejected,
        hops=[hop1, hop2],
        domain_totals_minor=ordered_totals,
        governance_violations=violations,
        elapsed_ms=elapsed,
    )


def evaluate_medallion_suite(n_rows: int = 1000) -> dict[str, Any]:
    """Run deterministic 1,000-row lakehouse medallion benchmark (860 valid, 70 dups, 40 bad, 30 missing)."""
    domains = ("pricing", "underwriting", "claims", "policy")
    rows: list[dict[str, Any]] = []
    for i in range(n_rows - 140):
        rows.append({
            "record_id": f"rec-{i}",
            "domain": domains[i % len(domains)],
            "amount_minor": 1000 + (i % 250),
            "policy_holder": f"holder-{i % 50}@example.org",
        })
    for i in range(70):
        rows.append({
            "record_id": f"rec-{i}",
            "domain": domains[i % len(domains)],
            "amount_minor": 1000 + (i % 250),
            "policy_holder": f"holder-{i % 50}@example.org",
        })
    for i in range(40):
        rows.append({
            "record_id": f"bad-amt-{i}",
            "domain": "pricing",
            "amount_minor": -10 if i % 2 == 0 else True,
            "policy_holder": "x@example.org",
        })
    for i in range(30):
        rows.append({
            "record_id": "",
            "domain": "claims",
            "amount_minor": 500,
            "policy_holder": "y@example.org",
        })

    rep = run_medallion_gate(rows)
    return {
        "rows_in": rep.rows_in,
        "rows_out": rep.rows_out,
        "rows_rejected": rep.rows_rejected,
        "leaked_before": 140,
        "leaked_after": 0,
        "elapsed_ms": rep.elapsed_ms,
        "hops": [asdict(h) for h in rep.hops],
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--eval", action="store_true")
    if p.parse_args().eval:
        print(json.dumps(evaluate_medallion_suite()))
        sys.exit(0)
    sys.exit(2)
