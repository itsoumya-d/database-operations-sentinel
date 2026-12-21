import json
from pathlib import Path
import subprocess
import sys

from bench.run_benchmark import (
    BENCHMARK_SCENARIOS,
    evaluate_naive_baseline,
    run_failover_benchmark,
    write_benchmark_results,
)


def test_benchmark_normal_and_baseline_lift():
    report = run_failover_benchmark()
    assert report["total_cases"] == len(BENCHMARK_SCENARIOS)
    assert report["total_cases"] == 12
    assert report["sentinel_passed"] == 12
    assert report["naive_baseline_passed"] < report["sentinel_passed"]
    assert report["controls_checked_pct"] == 100.0
    assert report["p95_latency_ms"] >= report["p50_latency_ms"] >= 0.0


def test_benchmark_conservation_and_artifacts(tmp_path: Path):
    report = run_failover_benchmark()
    rows = report["scenarios"]
    assert len(rows) == report["total_cases"]
    passed = sum(1 for r in rows if r["sentinel_match"])
    failed = sum(1 for r in rows if not r["sentinel_match"])
    assert passed + failed == report["total_cases"]

    json_path, md_path = write_benchmark_results(report, out_dir=tmp_path)
    assert json_path.is_file()
    assert md_path.is_file()

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded["sentinel_passed"] == 12
    md_text = md_path.read_text(encoding="utf-8")
    assert "Failover Policy Benchmark Results" in md_text
    assert "| Metric | Naive Baseline | FailoverEvaluator |" in md_text


def test_benchmark_cli_entrypoint_runs_cleanly(tmp_path: Path):
    out_dir = tmp_path / "results"
    proc = subprocess.run(
        [sys.executable, "-m", "bench.run_benchmark", "--out-dir", str(out_dir)],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["sentinel_passed"] == 12
    assert payload["controls_checked_pct"] == 100.0
    assert (out_dir / "benchmark.json").is_file()
    assert (out_dir / "latest.md").is_file()
    assert evaluate_naive_baseline(BENCHMARK_SCENARIOS[3]) != BENCHMARK_SCENARIOS[3].expected
