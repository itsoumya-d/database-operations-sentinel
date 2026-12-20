"""Integration tests for the aeo_geo -> database-operations-sentinel runbook gate."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

import pytest

from integrations.aeo_geo.adapter import (
    AdapterError,
    fetch_crawl_records,
    main,
    records_to_rag_documents,
    run_runbook_gate,
)
from sentinel.rag_retrieval_gate import RagPolicy

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = ROOT / "integrations" / "aeo_geo" / "fixtures" / "crawl_fixture.json"
EXAMPLE_PATH = ROOT / "integrations" / "aeo_geo" / "example.py"


class _StubState:
    def __init__(self, status: int, response: Dict[str, Any]) -> None:
        self.status = status
        self.response = response
        self.requests: List[Dict[str, Any]] = []


def _start_stub_server(state: _StubState):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            state.requests.append(
                {
                    "path": self.path,
                    "content_type": self.headers.get("Content-Type", ""),
                    "body": json.loads(raw) if raw else {},
                }
            )
            payload = json.dumps(state.response).encode("utf-8")
            self.send_response(state.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_end_to_end_fixture_gates_cross_tenant_scope_and_injection() -> None:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    result = run_runbook_gate(
        payload["query"],
        payload["records"],
        tenant_id=payload["tenant_id"],
        access_scopes=payload["access_scopes"],
        policy=RagPolicy(top_k=3, min_score=0.2),
    )

    assert result.sla_ok is True
    assert result.dropped_acl == 2
    assert result.dropped_injection == 1
    assert [doc.doc_id for doc in result.results] == ["doc-aws-rds", "doc-linux-ci"]


def test_example_cli_exit_zero_and_json_output() -> None:
    proc = subprocess.run(
        [sys.executable, str(EXAMPLE_PATH)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout)
    assert summary["sla_ok"] is True
    assert summary["dropped_acl"] == 2
    assert summary["dropped_injection"] == 1
    assert summary["passed"] == 2
    assert summary["ranked_doc_ids"] == ["doc-aws-rds", "doc-linux-ci"]


def test_http_adapter_calls_aeo_geo_contract_and_gates_result() -> None:
    stub = _StubState(
        status=200,
        response={
            "markdown": "AWS RDS failover runbook with Linux health checks.",
            "metadata": {
                "doc_id": "doc-live-stub",
                "tenant_id": "ops-prod",
                "required_scope": "read:runbooks",
                "tags": ["aws", "rds", "failover", "linux"],
            },
        },
    )
    server, thread = _start_stub_server(stub)
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/api/crawl-site"
        records = fetch_crawl_records(
            endpoint,
            ["https://docs.example.com/runbooks/aws-rds-failover"],
        )
        result = run_runbook_gate(
            "aws rds failover",
            records,
            tenant_id="ops-prod",
            access_scopes=["read:runbooks"],
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert len(stub.requests) == 1
    assert stub.requests[0]["path"] == "/api/crawl-site"
    assert stub.requests[0]["content_type"] == "application/json"
    assert stub.requests[0]["body"] == {
        "action": "SCRAPE",
        "url": "https://docs.example.com/runbooks/aws-rds-failover",
    }
    assert result.sla_ok is True
    assert [doc.doc_id for doc in result.results] == ["doc-live-stub"]


def test_http_adapter_rejects_bad_status_and_malformed_payload() -> None:
    err_stub = _StubState(status=500, response={"error": "upstream unavailable"})
    server, thread = _start_stub_server(err_stub)
    try:
        endpoint = f"http://127.0.0.1:{server.server_address[1]}/api/crawl-site"
        with pytest.raises(AdapterError, match="500"):
            fetch_crawl_records(endpoint, ["https://docs.example.com/a"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    bad_stub = _StubState(status=200, response={"metadata": {}})
    server2, thread2 = _start_stub_server(bad_stub)
    try:
        endpoint2 = f"http://127.0.0.1:{server2.server_address[1]}/api/crawl-site"
        with pytest.raises(AdapterError, match="markdown"):
            fetch_crawl_records(endpoint2, ["https://docs.example.com/a"])
    finally:
        server2.shutdown()
        server2.server_close()
        thread2.join(timeout=2)


def test_records_to_rag_documents_rejects_empty_and_invalid_tags() -> None:
    with pytest.raises(AdapterError, match="empty"):
        records_to_rag_documents([], default_tenant_id="ops-prod")

    with pytest.raises(AdapterError, match="markdown"):
        records_to_rag_documents(
            [{"metadata": {"doc_id": "d1"}}],
            default_tenant_id="ops-prod",
        )

    with pytest.raises(AdapterError, match="tags"):
        records_to_rag_documents(
            [{"markdown": "Runbook text", "metadata": {"tags": "aws"}}],
            default_tenant_id="ops-prod",
        )


def test_cli_missing_source_and_missing_fixture_exit_two() -> None:
    assert main(["--query", "aws failover"]) == 2
    assert main(["--fixture", str(ROOT / "does-not-exist.json")]) == 2
