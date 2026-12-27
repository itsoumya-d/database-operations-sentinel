"""Runs the original `evaluate_verified_proposals` of this repo and writes fixtures/evaluate_verified_proposals.json.

The Rust core in rust/evaluate_verified_proposals must give the same answer for every case.
"""

import dataclasses
import enum
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "integrations" / "surface-karya"))

from adapter import evaluate_verified_proposals  # noqa: E402

def _node(node_id, role, **kw):
    d = {"node_id": node_id, "role": role}
    d.update(kw)
    return d


# Each case: ("short_name", [first argument, second argument, ...]).
CASES = [
    # 6 normal cases with distinct outcomes
    (
        "steady_state_healthy_primary",
        [[{
            "cluster_id": "pg-prod-1",
            "verification": {"passed": True, "score": 96},
            "primary": _node("p1", "primary", connection_utilization_pct=42.0),
            "replicas": [_node("r1", "standby", replication_lag_seconds=0.1)],
        }]],
    ),
    (
        "blocked_unverified_payload",
        [[{
            "cluster_id": "pg-prod-2",
            "verification": {"passed": False, "score": 45, "violations": ["missing_header"]},
            "primary": _node("p1", "primary"),
        }]],
    ),
    (
        "promote_lowest_lag_replica",
        [[{
            "cluster_id": "pg-failover",
            "verification": {"passed": True, "score": 92.5},
            "primary": None,
            "replicas": [
                _node("r-slow", "replica", replication_lag_seconds=2.4),
                _node("r-fast", "standby", replication_lag_seconds=0.2),
            ],
        }]],
    ),
    (
        "degraded_manual_review_on_primary_saturation",
        [[{
            "cluster_id": "mssql-sat",
            "engine": "sql_server",
            "verification": {"passed": True, "score": 88},
            "primary": _node("p1", "primary", engine="sql_server", connection_utilization_pct=91.0),
            "replicas": [_node("r1", "standby", engine="sql_server")],
        }]],
    ),
    (
        "blocked_insufficient_quorum",
        [[{
            "cluster_id": "pg-no-quorum",
            "verification": {"passed": True, "score": 80},
            "primary": _node("p1", "primary", is_alive=False),
            "replicas": [_node("r1", "standby", is_alive=False)],
        }]],
    ),
    (
        "blocked_replica_lag_exceeded",
        [[{
            "cluster_id": "az-laggy",
            "engine": "azure_sql",
            "verification": {"passed": True, "score": 85},
            "primary": None,
            "replicas": [_node("r1", "replica", engine="azure_sql", replication_lag_seconds=12.0)],
        }]],
    ),
    # 6 hard cases
    ("empty_records_list", [[]]),
    (
        "zero_score_boundary_unverified",
        [[{
            "cluster_id": "zero-score",
            "verification": {"passed": False, "score": 0, "violations": ["schema_fail"]},
        }]],
    ),
    (
        "limit_exact_lag_and_saturation_boundaries",
        [[
            {
                "cluster_id": "lag-exact-5",
                "verification": {"passed": True, "score": 100},
                "primary": None,
                "replicas": [_node("r-edge", "standby", replication_lag_seconds=5.0)],
            },
            {
                "cluster_id": "conn-exact-85",
                "verification": {"passed": True, "score": 100},
                "primary": _node("p-edge", "primary", connection_utilization_pct=85.0),
                "replicas": [],
            },
        ]],
    ),
    (
        "negative_async_replica_disqualified",
        [[{
            "cluster_id": "async-only",
            "verification": {"passed": True, "score": 90},
            "primary": None,
            "replicas": [_node("r-async", "replica", sync_state="asynchronous", replication_lag_seconds=0.05)],
        }]],
    ),
    (
        "unicode_cluster_and_violation_text",
        [[{
            "cluster_id": "clüster-東京",
            "verification": {"passed": False, "score": 50, "violations": ["café-違反"]},
        }]],
    ),
    (
        "invalid_score_over_100",
        [[{
            "cluster_id": "bad-score",
            "verification": {"passed": True, "score": 105},
        }]],
    ),
]


def call(args):
    """Calls the original function with the arguments of one case."""
    return evaluate_verified_proposals(*args)


def plain(value):
    """Turns a result into plain JSON data."""
    if dataclasses.is_dataclass(value):
        return plain(dataclasses.asdict(value))
    if isinstance(value, enum.Enum):
        return plain(value.value)
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def main():
    cases = []
    for name, args in CASES:
        case = {"name": name, "args": plain(args)}
        try:
            case["expected"] = plain(call(args))
        except Exception as error:
            case["error"] = type(error).__name__
        cases.append(case)
    data = {"unit": "evaluate_verified_proposals", "source": "integrations/surface-karya/adapter.py:evaluate_verified_proposals", "cases": cases}
    out = ROOT / "fixtures" / "evaluate_verified_proposals.json"
    out.parent.mkdir(exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False)
    out.write_text(text + "\n", encoding="utf-8")
    print(f"{len(cases)} cases written to fixtures/evaluate_verified_proposals.json")


if __name__ == "__main__":
    main()
