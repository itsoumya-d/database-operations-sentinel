"""End-to-end runnable example: DE failover policy, compliance checks, and repair loop."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sentinel.config import FailoverPolicy
from sentinel.country_pack import evaluate_country_compliance
from sentinel.engine import DatabaseEngineType, NodeRole, NodeTelemetry, SyncState
from sentinel.evaluator import FailoverEvaluator
from sentinel.verify_repair import repair_output


def _compliant_de_state() -> dict:
    return {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 24,
        "retention_days": 180,
        "max_retention_days": 365,
        "restricted_transfer": True,
        "transfer_mechanism": "standard_contractual_clauses",
        "automated_processing_staff": 25,
        "dpia_required": True,
        "commercial_data_transfer": False,
        "dpo_appointed": True,
        "books_retention_years": 10,
        "booking_vouchers_retention_years": 8,
        "business_letters_retention_years": 6,
        "tax_storage_location": "de",
        "finanzbehoerde_approved": False,
    }


def run_demo() -> dict:
    policy = FailoverPolicy.from_country("de")
    evaluator = FailoverEvaluator(policy)
    replicas = [
        NodeTelemetry(
            node_id="pg-standby-01",
            engine=DatabaseEngineType.POSTGRESQL,
            role=NodeRole.STANDBY,
            is_alive=True,
            sync_state=SyncState.SYNCHRONIZED,
            replication_lag_seconds=0.04,
            connection_utilization_pct=38.0,
        ),
        NodeTelemetry(
            node_id="pg-standby-02",
            engine=DatabaseEngineType.POSTGRESQL,
            role=NodeRole.STANDBY,
            is_alive=True,
            sync_state=SyncState.ASYNCHRONOUS,
            replication_lag_seconds=12.5,
            connection_utilization_pct=41.0,
        ),
    ]
    report = evaluator.evaluate_cluster(
        cluster_id="pg-prod-eu",
        engine=DatabaseEngineType.POSTGRESQL,
        primary=None,
        replicas=replicas,
    )

    compliant = evaluate_country_compliance("de", _compliant_de_state())
    bad_state = _compliant_de_state()
    bad_state["breach_notify_sla_hours"] = 96
    non_compliant = evaluate_country_compliance("de", bad_state)

    broken_payload = {
        "cluster_id": "pg-prod-eu",
        "engine": "POSTGRESQL",
        "timestamp_iso": "2026-12-31T00:00:00",
        "primary": {"node_id": "pg-prim-01", "is_alive": "false"},
        "governance": {
            "recommendation": "NONE_STEADY_STATE",
            "recommended_target_node_id": None,
            "rationale": "Steady state check.",
        },
        "replicas_evaluated": [
            {
                "node_id": "pg-standby-01",
                "role": "REPLICA",
                "is_alive": True,
                "sync_state": "SYNCHRONIZED",
                "replication_lag_seconds": -0.2,
                "connection_utilization_pct": 115.0,
                "transaction_log_used_pct": 12.0,
            }
        ],
    }
    repaired = repair_output(broken_payload)

    return {
        "failover_recommendation": report.recommendation.value,
        "promoted_target": report.recommended_target_node_id,
        "de_controls_total": compliant.controls_total,
        "de_controls_passed_compliant": compliant.controls_passed,
        "de_controls_passed_non_compliant": non_compliant.controls_passed,
        "repair_score_before": repaired.score_before,
        "repair_score_after": repaired.score_after,
        "repair_passed": repaired.passed,
    }


def main() -> int:
    print(json.dumps(run_demo(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
