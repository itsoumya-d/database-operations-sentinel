//! Parity: the crate must agree with the original `evaluate_verified_proposals` on every case of `fixtures/evaluate_verified_proposals.json`.
use serde_json::Value;

/// One case. `args` holds the arguments of the original function, in order.
/// An input that the crate refuses must give `Err`.
fn parse_node(v: &Value) -> Result<evaluate_verified_proposals::NodeTelemetry, String> {
    let node_id = v["node_id"].as_str().ok_or("node_id")?.to_string();
    let engine = evaluate_verified_proposals::DatabaseEngine::parse(
        v.get("engine")
            .and_then(Value::as_str)
            .unwrap_or("postgresql"),
    )
    .map_err(|e| e.to_string())?;
    let role = evaluate_verified_proposals::NodeRole::parse(v["role"].as_str().ok_or("role")?)
        .map_err(|e| e.to_string())?;
    let sync_state = evaluate_verified_proposals::SyncState::parse(
        v.get("sync_state")
            .and_then(Value::as_str)
            .unwrap_or("synchronized"),
    )
    .map_err(|e| e.to_string())?;
    Ok(evaluate_verified_proposals::NodeTelemetry {
        node_id,
        engine,
        role,
        is_alive: v.get("is_alive").and_then(Value::as_bool).unwrap_or(true),
        sync_state,
        replication_lag_seconds: v
            .get("replication_lag_seconds")
            .and_then(Value::as_f64)
            .unwrap_or(0.0),
        connection_utilization_pct: v
            .get("connection_utilization_pct")
            .and_then(Value::as_f64)
            .unwrap_or(0.0),
        transaction_log_used_pct: v
            .get("transaction_log_used_pct")
            .and_then(Value::as_f64)
            .unwrap_or(0.0),
        deadlocks_last_interval: v
            .get("deadlocks_last_interval")
            .and_then(Value::as_i64)
            .unwrap_or(0),
    })
}

fn run_case(args: &[Value]) -> Result<Value, String> {
    let arr = args.first().and_then(Value::as_array).ok_or("records")?;
    let mut records = Vec::with_capacity(arr.len());
    for rec in arr {
        let cluster_id = rec
            .get("cluster_id")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let ver = rec
            .get("verification")
            .and_then(Value::as_object)
            .ok_or("verification")?;
        let passed = ver.get("passed").and_then(Value::as_bool).ok_or("passed")?;
        let score = ver.get("score").and_then(Value::as_f64).ok_or("score")?;
        let violations = ver
            .get("violations")
            .and_then(Value::as_array)
            .map(|xs| {
                xs.iter()
                    .filter_map(Value::as_str)
                    .map(ToString::to_string)
                    .collect()
            })
            .unwrap_or_default();
        let engine = evaluate_verified_proposals::DatabaseEngine::parse(
            rec.get("engine")
                .and_then(Value::as_str)
                .unwrap_or("postgresql"),
        )
        .map_err(|e| e.to_string())?;
        let primary = match rec.get("primary") {
            Some(p) if !p.is_null() => Some(parse_node(p)?),
            _ => None,
        };
        let replicas = match rec.get("replicas").and_then(Value::as_array) {
            Some(rs) => rs.iter().map(parse_node).collect::<Result<Vec<_>, _>>()?,
            None => Vec::new(),
        };
        records.push(evaluate_verified_proposals::ProposalRecord {
            cluster_id,
            verification: evaluate_verified_proposals::Verification {
                passed,
                score,
                violations,
            },
            engine,
            primary,
            replicas,
        });
    }
    let decisions = evaluate_verified_proposals::evaluate_verified_proposals(&records, None)
        .map_err(|e| e.to_string())?;
    let json_items: Vec<Value> = decisions
        .into_iter()
        .map(|d| {
            serde_json::json!({
                "cluster_id": d.cluster_id,
                "verified": d.verified,
                "score": d.score,
                "recommendation": d.recommendation,
                "recommended_target_node_id": d.recommended_target_node_id,
                "violations": d.violations,
            })
        })
        .collect();
    Ok(Value::Array(json_items))
}

fn same(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) if x.is_f64() || y.is_f64() => {
            match (x.as_f64(), y.as_f64()) {
                (Some(x), Some(y)) => (x - y).abs() <= 1e-9 * x.abs().max(y.abs()).max(1.0),
                _ => false,
            }
        }
        (Value::Array(x), Value::Array(y)) => {
            x.len() == y.len() && x.iter().zip(y).all(|(x, y)| same(x, y))
        }
        (Value::Object(x), Value::Object(y)) => {
            x.len() == y.len() && x.iter().all(|(k, v)| y.get(k).is_some_and(|w| same(v, w)))
        }
        _ => a == b,
    }
}

#[test]
fn parity_with_the_original_on_every_case() {
    let path = concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../../fixtures/evaluate_verified_proposals.json"
    );
    let text = std::fs::read_to_string(path).expect("the fixtures file");
    let data: Value = serde_json::from_str(&text).expect("valid JSON");
    let cases = data["cases"].as_array().expect("a list of cases");
    assert!(cases.len() >= 10, "only {} cases", cases.len());
    for case in cases {
        let args = case["args"].as_array().expect("a list of arguments");
        match (run_case(args), case.get("expected")) {
            (Ok(got), Some(want)) => {
                assert!(same(&got, want), "{}: got {got}, want {want}", case["name"])
            }
            (Err(_), None) => {}
            (got, want) => panic!("{}: got {got:?}, want {want:?}", case["name"]),
        }
    }
}
