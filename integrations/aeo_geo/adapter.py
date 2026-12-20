"""Public-contract adapter from aeo_geo (/api/crawl-site) into sentinel.rag_retrieval_gate."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sentinel.rag_retrieval_gate import (
    RagDocument,
    RagEvaluationResult,
    RagPipelineError,
    RagPolicy,
    evaluate_rag_pipeline,
)


class AdapterError(RuntimeError):
    """Raised when the aeo_geo endpoint or JSON payload violates the expected contract."""


def _validate_record(record: Any, index: int) -> Dict[str, Any]:
    if not isinstance(record, dict):
        raise AdapterError(
            f"Record {index} must be a JSON object matching aeo_geo /api/crawl-site CrawlResult."
        )
    markdown = record.get("markdown")
    if not isinstance(markdown, str) or not markdown.strip():
        raise AdapterError(
            f"Record {index} is missing non-empty 'markdown'. Verify the /api/crawl-site response."
        )
    metadata = record.get("metadata", {})
    if not isinstance(metadata, dict):
        raise AdapterError(
            f"Record {index} has non-object 'metadata'. Expected a JSON object."
        )
    tags = metadata.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
        raise AdapterError(
            f"Record {index} metadata.tags must be a list of strings."
        )
    return record


def fetch_crawl_records(
    endpoint: str,
    urls: Sequence[str],
    *,
    timeout_seconds: float = 15.0,
) -> List[Dict[str, Any]]:
    """Call aeo_geo POST /api/crawl-site for each URL and validate the CrawlResult response."""
    if not endpoint.startswith(("http://", "https://")):
        raise AdapterError("endpoint must start with http:// or https://.")
    if not urls:
        raise AdapterError("urls must contain at least one page URL to crawl.")

    records: List[Dict[str, Any]] = []
    for index, url in enumerate(urls):
        body = json.dumps({"action": "SCRAPE", "url": url}).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise AdapterError(
                f"aeo_geo /api/crawl-site returned HTTP {exc.code} for {url}. "
                "Check endpoint availability and retry."
            ) from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise AdapterError(
                f"Failed to reach aeo_geo /api/crawl-site at {endpoint}: {exc}."
            ) from exc

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise AdapterError(
                f"aeo_geo /api/crawl-site returned invalid JSON for {url}."
            ) from exc

        validated = _validate_record(payload, index)
        validated.setdefault("url", url)
        records.append(validated)
    return records


def records_to_rag_documents(
    records: Sequence[Dict[str, Any]],
    *,
    default_tenant_id: str,
    default_scope: str = "read:docs",
) -> List[RagDocument]:
    """Convert validated aeo_geo CrawlResult records into RagDocument items."""
    if not records:
        raise AdapterError("records must not be empty. Provide a fixture or --endpoint/--url.")

    docs: List[RagDocument] = []
    for index, raw in enumerate(records):
        record = _validate_record(raw, index)
        metadata = record.get("metadata", {})
        doc_id = str(metadata.get("doc_id") or record.get("url") or f"doc-{index}")
        tenant_id = str(metadata.get("tenant_id") or default_tenant_id)
        required_scope = str(metadata.get("required_scope") or default_scope)
        tags = tuple(metadata.get("tags", []))
        docs.append(
            RagDocument(
                doc_id=doc_id,
                tenant_id=tenant_id,
                text=record["markdown"].strip(),
                tags=tags,
                required_scope=required_scope,
            )
        )
    return docs


def run_runbook_gate(
    query: str,
    records: Sequence[Dict[str, Any]],
    *,
    tenant_id: str,
    access_scopes: Sequence[str],
    policy: RagPolicy = RagPolicy(),
) -> RagEvaluationResult:
    """Gate crawled aeo_geo records through sentinel.rag_retrieval_gate unchanged."""
    documents = records_to_rag_documents(
        records,
        default_tenant_id=tenant_id,
    )
    return evaluate_rag_pipeline(
        query,
        documents,
        tenant_id=tenant_id,
        access_scopes=access_scopes,
        policy=policy,
    )


def summarize_result(result: RagEvaluationResult) -> Dict[str, Any]:
    """Serialize a RagEvaluationResult into a compact JSON-friendly summary."""
    return {
        "tenant_id": result.tenant_id,
        "sla_ok": result.sla_ok,
        "passed": len(result.results),
        "dropped_acl": result.dropped_acl,
        "dropped_injection": result.dropped_injection,
        "dropped_low_score": result.dropped_low_score,
        "latency_ms": round(result.latency_ms, 3),
        "ranked_doc_ids": [item.doc_id for item in result.results],
        "blocked_reasons": list(result.blocked_reasons),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Gate aeo_geo /api/crawl-site output through sentinel.rag_retrieval_gate."
    )
    parser.add_argument("--fixture", help="Path to a recorded CrawlResult fixture JSON file.")
    parser.add_argument("--endpoint", help="Base aeo_geo /api/crawl-site POST URL.")
    parser.add_argument("--url", action="append", default=[], help="Page URL to scrape (repeatable).")
    parser.add_argument("--query", help="Runbook search query.")
    parser.add_argument("--tenant", default="ops-prod", help="Caller tenant ID.")
    parser.add_argument(
        "--scope",
        action="append",
        default=[],
        help="Caller access scope (repeatable; defaults to fixture scopes or read:docs).",
    )
    args = parser.parse_args(argv)

    try:
        if args.fixture:
            fixture_path = Path(args.fixture)
            if not fixture_path.is_file():
                raise AdapterError(f"Fixture file not found: {fixture_path}")
            payload = json.loads(fixture_path.read_text(encoding="utf-8"))
            query = args.query or payload.get("query", "")
            tenant_id = args.tenant if args.tenant != "ops-prod" else payload.get("tenant_id", args.tenant)
            scopes = args.scope or payload.get("access_scopes", ["read:docs"])
            records = payload.get("records", [])
        elif args.endpoint and args.url:
            if not args.query:
                raise AdapterError("Provide --query when crawling live via --endpoint.")
            query = args.query
            tenant_id = args.tenant
            scopes = args.scope or ["read:docs"]
            records = fetch_crawl_records(args.endpoint, args.url)
        else:
            raise AdapterError("Provide either --fixture <path> or both --endpoint <url> and --url <page>.")

        result = run_runbook_gate(
            query,
            records,
            tenant_id=tenant_id,
            access_scopes=scopes,
        )
    except (AdapterError, RagPipelineError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    print(json.dumps(summarize_result(result), indent=2))
    return 0 if result.sla_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
