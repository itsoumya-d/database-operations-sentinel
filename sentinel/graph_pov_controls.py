"""BFSI and enterprise graph database Proof-of-Value governance controls."""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable

ALLOWED_ROLES = {"reader", "analyst", "auditor", "admin_approved", "superuser"}
SAFE_ROLES = {"reader", "analyst", "auditor", "admin_approved"}
VALID_CLOUDS = {"aws", "gcp", "azure", "hybrid"}
UNBOUNDED_TRAVERSAL_RE = re.compile(r"\[\s*:[A-Za-z0-9_]+\s*\*\s*(?:\.\.)?\s*\]")


class GraphControlError(Exception):
    """Coded validation or probe failure for graph PoV governance controls."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ControlOutcome:
    control_id: str
    clause: str
    source: str
    passed: bool
    why: str
    remediation: str


@dataclass(frozen=True)
class GraphPovControlReport:
    pov_id: str
    passed: bool
    controls_checked: int
    controls_total: int
    controls_passed: int
    outcomes: list[ControlOutcome]
    evidence_path: str | None


def _validate_spec(spec: Any) -> dict[str, Any]:
    if not isinstance(spec, dict) or not spec:
        raise GraphControlError("EMPTY_INPUT", "spec must be a non-empty dictionary")
    if not str(spec.get("pov_id", "")).strip():
        raise GraphControlError("EMPTY_INPUT", "pov_id is required")
    queries = spec.get("queries")
    if queries == [] or queries is None:
        raise GraphControlError("EMPTY_INPUT", "queries must be a non-empty list")
    if not isinstance(queries, list):
        raise GraphControlError("MALFORMED_SPEC", "queries must be a list of query descriptors")
    topo = spec.get("topology")
    if topo == {} or topo is None:
        raise GraphControlError("EMPTY_INPUT", "topology is required")
    if not isinstance(topo, dict):
        raise GraphControlError("MALFORMED_SPEC", "topology must be a dictionary")

    role = str(spec.get("role", "")).strip()
    if role not in ALLOWED_ROLES:
        raise GraphControlError("MALFORMED_SPEC", f"unsupported role '{role}'")
    cloud = spec.get("cloud")
    if not isinstance(cloud, dict) or str(cloud.get("provider", "")).lower() not in VALID_CLOUDS:
        raise GraphControlError("MALFORMED_SPEC", "cloud.provider must be one of aws, gcp, azure, hybrid")

    roi = spec.get("roi") or {}
    if not isinstance(roi, dict):
        raise GraphControlError("MALFORMED_SPEC", "roi must be a dictionary")
    for k in ("baseline_ms", "graph_ms"):
        if k in roi and (not isinstance(roi[k], (int, float)) or roi[k] <= 0):
            raise GraphControlError("OUT_OF_RANGE", f"roi.{k} must be > 0 (got {roi[k]})")
    for q in queries:
        if not isinstance(q, dict):
            raise GraphControlError("MALFORMED_SPEC", "every query entry must be a dictionary")
        if "max_hops" in q and (not isinstance(q["max_hops"], int) or q["max_hops"] < 0):
            raise GraphControlError("OUT_OF_RANGE", "query.max_hops must be >= 0")
    return spec


def evaluate_graph_pov_controls(
    spec: Any,
    *,
    telemetry_probe: Callable[[str], dict[str, Any]] | None = None,
    evidence_out: str | Path | None = None,
) -> GraphPovControlReport:
    """Evaluate all 8 BFSI graph governance controls and optionally emit human-readable JSON evidence."""
    data = _validate_spec(spec)
    topo = dict(data["topology"])
    if telemetry_probe is not None:
        try:
            live = telemetry_probe(str(data.get("cluster_id", "")))
            if not isinstance(live, dict):
                raise ValueError("telemetry_probe must return a dict")
            topo.update(live)
        except Exception as exc:
            raise GraphControlError("DEPENDENCY_FAILURE", f"telemetry probe failed: {exc}") from exc

    role = data["role"]
    pii_labels = set(data.get("pii_labels") or [])
    pii_masked = bool(data.get("pii_masked", False))
    queries = data["queries"]
    unbounded = [q.get("name", "unnamed") for q in queries if q.get("max_hops", 0) > 6 or UNBOUNDED_TRAVERSAL_RE.search(q.get("cypher", "")) or "LIMIT" not in q.get("cypher", "").upper()]
    bad_idx = [
        q.get("name", "unnamed")
        for q in queries
        if not set(q.get("match_keys") or []).issubset(set(q.get("indexed_properties") or []))
        or float(q.get("max_p95_ms", 9999)) > 120.0
    ]
    lag = float(topo.get("max_lag_seconds", 999.0))
    quorum = int(topo.get("quorum_replicas", 0))
    cloud = data["cloud"]
    dr_ok = bool(str(cloud.get("primary_region", "")).strip() and str(cloud.get("backup_region", "")).strip() and cloud.get("primary_region") != cloud.get("backup_region"))
    roi = data.get("roi") or {}
    roi_ok = bool(roi.get("baseline_ms") and roi.get("graph_ms") and float(roi["graph_ms"]) < float(roi["baseline_ms"]))

    outcomes = [
        ControlOutcome("CTRL-01", "BFSI Access Clause 1.1: Least-privilege PoV execution role", "Clause 1.1 (Least Privilege)", role in SAFE_ROLES, "" if role in SAFE_ROLES else f"role '{role}' permits unguarded cluster mutations", "Switch PoV execution role to analyst, auditor, or admin_approved."),
        ControlOutcome("CTRL-02", "BFSI Privacy Clause 2.1: Redact PII labels prior to demo", "Clause 2.1 (PII Redaction)", (not pii_labels) or pii_masked, "" if ((not pii_labels) or pii_masked) else f"PII labels {sorted(pii_labels)} exposed without masking", "Enable pii_masked=True or remove raw PII fields from PoV projection."),
        ControlOutcome("CTRL-03", "Query Safety Clause 3.1: Bounded hops <= 6 and LIMIT required", "Clause 3.1 (Traversal Bound)", not unbounded, "" if not unbounded else f"queries lack bounded hops<=6 or LIMIT: {unbounded}", "Add explicit *1..4 hop cap <= 6 and LIMIT to each traversal."),
        ControlOutcome("CTRL-04", "Latency SLA Clause 3.2: Indexed match keys and p95 <= 120ms", "Clause 3.2 (Index Coverage)", not bad_idx, "" if not bad_idx else f"unindexed match_keys or p95>120ms in queries: {bad_idx}", "Add backing property index for every match_key to keep p95 <= 120ms."),
        ControlOutcome("CTRL-05", "Durability Clause 4.1: Replica lag <= 5.0s and quorum >= 2", "Clause 4.1 (HA Quorum)", lag <= 5.0 and quorum >= 2, "" if (lag <= 5.0 and quorum >= 2) else f"lag={lag}s (max 5.0s) or quorum={quorum} (min 2) out of policy", "Wait for replica catch-up <= 5.0s and restore quorum >= 2."),
        ControlOutcome("CTRL-06", "Audit Clause 5.1: Immutable query/write audit sink required", "Clause 5.1 (Audit Trail)", bool(data.get("audit_sink_enabled")), "" if data.get("audit_sink_enabled") else "audit_sink_enabled is False; PoV executions lack audit trace", "Enable audit_sink_enabled=True before executing BFSI workload."),
        ControlOutcome("CTRL-07", "Resilience Clause 6.1: Distinct cloud primary and backup regions", "Clause 6.1 (Multi-Region DR)", dr_ok, "" if dr_ok else "cloud primary_region and backup_region missing or identical", "Configure distinct backup_region across hyperscaler availability zones."),
        ControlOutcome("CTRL-08", "Technical Win Clause 7.1: Measured graph_ms faster than baseline_ms", "Clause 7.1 (ROI Baseline)", roi_ok, "" if roi_ok else "missing measured graph_ms < baseline_ms PoV benchmark", "Record baseline_ms vs faster graph_ms in roi before executive sign-off."),
    ]
    passed_count = sum(1 for o in outcomes if o.passed)
    saved_path: str | None = None
    if evidence_out is not None:
        out_p = Path(evidence_out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"pov_id": data["pov_id"], "passed": passed_count == len(outcomes), "controls_checked": len(outcomes), "controls_passed": passed_count, "outcomes": [asdict(o) for o in outcomes]}
        out_p.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        saved_path = str(out_p)

    return GraphPovControlReport(data["pov_id"], passed_count == len(outcomes), len(outcomes), len(outcomes), passed_count, outcomes, saved_path)


def evaluate_graph_pov_suite() -> dict[str, int]:
    """Compare naive 2-control check vs full 8-control automated check across 6 BFSI PoV specs."""
    base = {
        "pov_id": "bfsi-kyc-01",
        "cluster_id": "c-01",
        "role": "analyst",
        "pii_labels": ["Customer"],
        "pii_masked": True,
        "audit_sink_enabled": True,
        "cloud": {"provider": "aws", "primary_region": "ap-south-1", "backup_region": "eu-west-1"},
        "topology": {"max_lag_seconds": 1.0, "quorum_replicas": 3},
        "queries": [{"name": "kyc", "cypher": "MATCH (c:Customer)-[:OWNS*1..3]->(a) RETURN c LIMIT 25", "max_hops": 3, "indexed_properties": ["id"], "match_keys": ["id"], "max_p95_ms": 35.0}],
        "roi": {"baseline_ms": 480.0, "graph_ms": 22.0},
    }
    cases = [
        base,
        {**base, "pov_id": "bfsi-aml-02", "pii_masked": False},
        {**base, "pov_id": "bfsi-tx-03", "queries": [{"name": "tx", "cypher": "MATCH (c:Customer)-[:SENT*]->(a) RETURN a", "max_hops": 8, "indexed_properties": [], "match_keys": ["id"], "max_p95_ms": 300.0}]},
        {**base, "pov_id": "bfsi-ha-04", "topology": {"max_lag_seconds": 9.0, "quorum_replicas": 1}},
        {**base, "pov_id": "bfsi-aud-05", "audit_sink_enabled": False},
        {**base, "pov_id": "bfsi-dr-06", "cloud": {"provider": "gcp", "primary_region": "asia-south1", "backup_region": "asia-south1"}},
    ]
    naive_checked = 0
    guarded_checked = 0
    for c in cases:
        if str(c.get("pov_id", "")).strip() and c.get("role") in SAFE_ROLES:
            naive_checked += 2
        guarded_checked += evaluate_graph_pov_controls(c).controls_checked
    return {"specs_total": len(cases), "controls_per_spec": 8, "naive_checked_total": naive_checked, "guarded_checked_total": guarded_checked}


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--eval", action="store_true")
    args = p.parse_args()
    if args.eval:
        print(json.dumps(evaluate_graph_pov_suite()))
        sys.exit(0)
    sys.exit(2)
