"""Declarative rubric verifier and bounded mechanical repair loop."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_RUBRIC_PATH = Path(__file__).with_name("rubric.json")
VALID_ENGINES = {"postgresql", "sql_server", "azure_sql"}
VALID_ROLES = {"primary", "standby", "replica", "witness"}
VALID_SYNC_STATES = {"synchronized", "synchronizing", "asynchronous", "not_synchronizing", "unknown"}


@dataclass
class CheckResult:
    check_id: str
    passed: bool
    weight: int
    mechanical: bool
    detail: str = ""


@dataclass
class VerificationResult:
    score: int
    passed: bool
    threshold: int
    checks: List[CheckResult]
    mechanical_issues: List[str] = field(default_factory=list)
    reported_issues: List[str] = field(default_factory=list)


@dataclass
class RepairResult:
    output: Dict[str, Any]
    score_before: int
    score_after: int
    passed: bool
    rounds: int
    fixes_applied: List[str]
    reported_issues: List[str]
    ledger: List[str]


def load_rubric(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load and validate rubric weights from rubric.json."""
    target = Path(path) if path is not None else DEFAULT_RUBRIC_PATH
    if not target.exists():
        raise FileNotFoundError(f"Rubric file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
        raise ValueError("Rubric JSON must be an object containing a checks list")
    total_weight = sum(int(c.get("weight", 0)) for c in data["checks"])
    if total_weight != 100:
        raise ValueError(f"Rubric check weights must sum to 100, got {total_weight}")
    return data


def _is_utc_iso(ts: Any) -> bool:
    if not isinstance(ts, str) or not ts.strip() or ts != ts.strip():
        return False
    val = ts.strip()
    if not (val.endswith("Z") or val.endswith("+00:00")):
        return False
    try:
        datetime.fromisoformat(val.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _coerce_bool(val: Any) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return None


def _run_check(check_id: str, payload: Dict[str, Any]) -> Tuple[bool, str]:
    if check_id == "timestamp_utc_iso":
        ok = _is_utc_iso(payload.get("timestamp_iso"))
        return ok, "" if ok else "timestamp_iso missing or not UTC ISO-8601"
    if check_id == "engine_canonical_enum":
        eng = payload.get("engine")
        ok = isinstance(eng, str) and eng in VALID_ENGINES
        return ok, "" if ok else f"engine '{eng}' is not canonical"
    if check_id == "primary_fields_present":
        prim = payload.get("primary")
        ok = (
            isinstance(prim, dict)
            and isinstance(prim.get("is_alive"), bool)
            and isinstance(prim.get("is_saturated"), bool)
        )
        return ok, "" if ok else "primary must define boolean is_alive and is_saturated"
    if check_id == "replicas_metrics_in_range":
        reps = payload.get("replicas_evaluated")
        if not isinstance(reps, list):
            return False, "replicas_evaluated must be a list"
        for idx, r in enumerate(reps):
            if not isinstance(r, dict):
                return False, f"replica[{idx}] must be an object"
            if r.get("role") not in VALID_ROLES or r.get("sync_state") not in VALID_SYNC_STATES:
                return False, f"replica[{idx}] has non-canonical role or sync_state"
            lag = r.get("replication_lag_seconds", 0.0)
            conn = r.get("connection_utilization_pct", 0.0)
            logp = r.get("transaction_log_used_pct", 0.0)
            if lag is None or lag < 0.0 or not (0.0 <= conn <= 100.0) or not (0.0 <= logp <= 100.0):
                return False, f"replica[{idx}] has out-of-range metric"
        return True, ""
    if check_id == "cluster_identity_present":
        cid = payload.get("cluster_id")
        gov = payload.get("governance") or {}
        rat = gov.get("rationale") if isinstance(gov, dict) else None
        ok = isinstance(cid, str) and bool(cid.strip()) and isinstance(rat, str) and bool(rat.strip())
        return ok, "" if ok else "cluster_id or governance.rationale is empty"
    if check_id == "governance_target_consistency":
        gov = payload.get("governance") or {}
        if not isinstance(gov, dict):
            return False, "governance must be an object"
        if gov.get("recommendation") == "PROMOTE_REPLICA":
            target = gov.get("recommended_target_node_id")
            reps = payload.get("replicas_evaluated") or []
            match = next((r for r in reps if isinstance(r, dict) and r.get("node_id") == target), None)
            if not target or not match or not match.get("is_alive"):
                return False, f"PROMOTE_REPLICA target '{target}' missing or not alive"
        return True, ""
    raise ValueError(f"Unsupported rubric check: {check_id}")


def verify_output(payload: Dict[str, Any], rubric: Optional[Dict[str, Any]] = None) -> VerificationResult:
    """Score ClusterHealthReport JSON output 0..100 against the rubric."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dictionary")
    rub = rubric if rubric is not None else load_rubric()
    threshold = int(rub.get("pass_threshold", 80))
    results: List[CheckResult] = []
    mech: List[str] = []
    human: List[str] = []
    score = 0
    for chk in rub["checks"]:
        cid = chk["id"]
        w = int(chk["weight"])
        is_mech = bool(chk.get("mechanical", False))
        ok, detail = _run_check(cid, payload)
        if ok:
            score += w
        elif is_mech:
            mech.append(f"{cid}: {detail}")
        else:
            human.append(f"{cid}: {detail}")
        results.append(CheckResult(check_id=cid, passed=ok, weight=w, mechanical=is_mech, detail=detail))
    return VerificationResult(
        score=score,
        passed=score >= threshold,
        threshold=threshold,
        checks=results,
        mechanical_issues=mech,
        reported_issues=human,
    )


def _apply_mechanical_repairs(doc: Dict[str, Any]) -> List[str]:
    fixes: List[str] = []
    ts = doc.get("timestamp_iso")
    if isinstance(ts, str) and ts.strip():
        norm_ts = ts.strip()
        if not (norm_ts.endswith("Z") or norm_ts.endswith("+00:00")):
            try:
                datetime.fromisoformat(norm_ts)
                norm_ts = f"{norm_ts}Z"
            except ValueError:
                pass
        if norm_ts != ts:
            doc["timestamp_iso"] = norm_ts
            fixes.append("normalized timestamp_iso to UTC ISO-8601")

    eng = doc.get("engine")
    if isinstance(eng, str):
        norm_eng = eng.strip().lower().replace("-", "_").replace(" ", "_")
        if norm_eng in VALID_ENGINES and norm_eng != eng:
            doc["engine"] = norm_eng
            fixes.append(f"normalized engine '{eng}' -> '{norm_eng}'")

    prim = doc.get("primary")
    if isinstance(prim, dict):
        for flag in ("is_alive", "is_saturated"):
            if flag not in prim:
                prim[flag] = False
                fixes.append(f"defaulted missing primary.{flag} to False")
            else:
                coerced = _coerce_bool(prim[flag])
                if coerced is not None and type(prim[flag]) is not bool:
                    prim[flag] = coerced
                    fixes.append(f"coerced primary.{flag} to bool")

    reps = doc.get("replicas_evaluated")
    if isinstance(reps, list):
        for idx, r in enumerate(reps):
            if not isinstance(r, dict):
                continue
            for enum_key, allowed in (("role", VALID_ROLES), ("sync_state", VALID_SYNC_STATES)):
                raw = r.get(enum_key)
                if isinstance(raw, str):
                    low = raw.strip().lower().replace("-", "_").replace(" ", "_")
                    if low in allowed and low != raw:
                        r[enum_key] = low
                        fixes.append(f"normalized replica[{idx}].{enum_key}")
            lag = r.get("replication_lag_seconds")
            if isinstance(lag, (int, float)) and lag < 0.0:
                r["replication_lag_seconds"] = 0.0
                fixes.append(f"clamped negative replica[{idx}].replication_lag_seconds to 0.0")
            for pct_key in ("connection_utilization_pct", "transaction_log_used_pct"):
                val = r.get(pct_key)
                if isinstance(val, (int, float)) and (val < 0.0 or val > 100.0):
                    clamped = max(0.0, min(100.0, float(val)))
                    r[pct_key] = clamped
                    fixes.append(f"clamped replica[{idx}].{pct_key} to {clamped}")
    return fixes


def repair_output(
    payload: Dict[str, Any],
    rubric: Optional[Dict[str, Any]] = None,
    max_rounds: Optional[int] = None,
    ledger_path: Optional[Path] = None,
) -> RepairResult:
    """Apply bounded mechanical repairs (max 3 rounds) and record a JSONL ledger."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dictionary")
    rub = rubric if rubric is not None else load_rubric()
    cap = int(max_rounds if max_rounds is not None else rub.get("max_rounds", 3))
    doc = copy.deepcopy(payload)
    initial = verify_output(doc, rub)
    score_before = initial.score
    current = initial
    all_fixes: List[str] = []
    ledger: List[str] = []
    rounds_run = 0

    for rnd in range(1, cap + 1):
        if current.passed:
            break
        step_fixes = _apply_mechanical_repairs(doc)
        if not step_fixes:
            break
        rounds_run = rnd
        all_fixes.extend(step_fixes)
        after = verify_output(doc, rub)
        entry = json.dumps({
            "round": rnd,
            "timestamp_iso": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "score_before": current.score,
            "score_after": after.score,
            "passed": after.passed,
            "fixes_applied": step_fixes,
            "reported_issues": after.reported_issues,
        })
        ledger.append(entry)
        current = after

    if ledger and ledger_path is not None:
        lp = Path(ledger_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        with lp.open("a", encoding="utf-8") as fh:
            for line in ledger:
                fh.write(line + "\n")

    return RepairResult(
        output=doc,
        score_before=score_before,
        score_after=current.score,
        passed=current.passed,
        rounds=rounds_run,
        fixes_applied=all_fixes,
        reported_issues=current.reported_issues,
        ledger=ledger,
    )


class OutputVerifier:
    """Stateful rubric verifier for ClusterHealthReport JSON payloads."""

    def __init__(self, rubric_path: Optional[Path] = None) -> None:
        self.rubric = load_rubric(rubric_path)

    def verify(self, payload: Dict[str, Any]) -> VerificationResult:
        return verify_output(payload, self.rubric)


class OutputRepairLoop:
    """Stateful bounded verify-and-repair controller with JSONL audit ledger."""

    def __init__(self, rubric_path: Optional[Path] = None, max_rounds: Optional[int] = None) -> None:
        self.rubric = load_rubric(rubric_path)
        self.max_rounds = max_rounds

    def run(self, payload: Dict[str, Any], ledger_path: Optional[Path] = None) -> RepairResult:
        return repair_output(payload, rubric=self.rubric, max_rounds=self.max_rounds, ledger_path=ledger_path)
