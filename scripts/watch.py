#!/usr/bin/env python3
"""Daily watch for official compliance source URLs tracked in sources.lock.json."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import html.parser
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

DEFAULT_LOCK_PATH = Path("sources.lock.json")
DEFAULT_WATCH_DIR = Path("watch")
_SENSITIVE_QUERY_RE = re.compile(
    r"(token|key|api_key|apikey|secret|password|passwd|auth|sig|signature|access_token)",
    re.IGNORECASE,
)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_MAX_CHANGED_LINES = 200


class _TextExtractor(html.parser.HTMLParser):
    """Strip HTML tags while skipping script, style, and noscript blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: List[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() in {"script", "style", "noscript"}:
            self._skip_depth += 1
        elif self._skip_depth == 0 and tag.lower() in {
            "p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section", "article"
        }:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif self._skip_depth == 0 and tag.lower() in {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def lines(self) -> List[str]:
        raw = "".join(self._chunks)
        out: List[str] = []
        for line in raw.splitlines():
            clean = re.sub(r"\s+", " ", line).strip()
            if clean:
                out.append(clean)
        return out


@dataclass
class WatchSummary:
    """Result summary of a single source-watch pass."""

    checked_count: int = 0
    changed_count: int = 0
    failed_count: int = 0
    changed_countries: List[str] = field(default_factory=list)
    changed_ids: List[str] = field(default_factory=list)
    failures: List[Dict[str, str]] = field(default_factory=list)
    written_files: List[str] = field(default_factory=list)


def strip_html_text(raw_html: str) -> List[str]:
    """Strip markup and scripts from HTML and return normalized non-empty lines."""
    parser = _TextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.lines()


def hash_lines(lines: List[str]) -> str:
    """Compute stable SHA-256 digest of normalized lines."""
    payload = "\n".join(lines).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def redact_url(url: str) -> str:
    """Strip userinfo and sensitive query values so logs never contain secrets."""
    parts = urllib.parse.urlsplit(url)
    hostname = parts.hostname or ""
    if parts.port is not None:
        netloc = f"{hostname}:{parts.port}"
    else:
        netloc = hostname
    if parts.query:
        pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        redacted_pairs = [
            (k, "REDACTED" if _SENSITIVE_QUERY_RE.search(k) else v)
            for k, v in pairs
        ]
        query = urllib.parse.urlencode(redacted_pairs)
    else:
        query = ""
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, query, ""))


def redact_text(text: str) -> str:
    """Redact any embedded URL credentials or sensitive query params from log messages."""
    return _URL_IN_TEXT_RE.sub(lambda m: redact_url(m.group(0)), text)


def default_fetcher(url: str, timeout: float = 15.0) -> str:
    """Fetch a public HTML source URL with a polite User-Agent and timeout."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "database-operations-sentinel-watch/0.1 (+https://github.com/itsoumya-d/database-operations-sentinel)"
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - URL comes from sources.lock.json
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.read().decode(charset, errors="replace")


def _load_or_init_lock(lock_path: Path, today: str) -> Dict[str, Any]:
    if not lock_path.is_file():
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        empty = {"checked_on": today, "sources": []}
        lock_path.write_text(json.dumps(empty, indent=2) + "\n", encoding="utf-8")
        return empty
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("sources"), list):
        raise ValueError(f"Malformed lock manifest at {lock_path}")
    return data


def _load_latest(watch_dir: Path, today: str) -> Dict[str, Any]:
    latest_path = watch_dir / "latest.json"
    if latest_path.is_file():
        data = json.loads(latest_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("updated_on", today)
            data.setdefault("countries", {})
            data.setdefault("sources", {})
            return data
    return {"updated_on": today, "countries": {}, "sources": {}}


def _diff_changed_lines(old_lines: List[str], new_lines: List[str]) -> List[str]:
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile="previous",
            tofile="current",
            lineterm="",
            n=1,
        )
    )
    changed = [line for line in diff if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))]
    return changed[:_MAX_CHANGED_LINES]


def run_watch(
    lock_path: Path = DEFAULT_LOCK_PATH,
    watch_dir: Path = DEFAULT_WATCH_DIR,
    fetcher: Optional[Callable[[str, float], str]] = None,
    today_str: Optional[str] = None,
    timeout: float = 15.0,
) -> WatchSummary:
    """Check every source_url in sources.lock.json and record changes under watch/."""
    today = today_str or datetime.now(timezone.utc).date().isoformat()
    fetch_fn = fetcher or default_fetcher
    lock_data = _load_or_init_lock(lock_path, today)
    latest = _load_latest(watch_dir, today)
    latest_sources: Dict[str, Any] = latest["sources"]
    latest_countries: Dict[str, Any] = latest["countries"]

    summary = WatchSummary()
    changes_by_country: Dict[str, List[Dict[str, Any]]] = {}

    for entry in lock_data["sources"]:
        sid = str(entry.get("id") or "").strip()
        country = str(entry.get("country") or entry.get("topic") or "default").strip().lower()
        source_url = str(entry.get("source_url") or "").strip()
        if not sid or not source_url:
            continue

        summary.checked_count += 1
        try:
            raw_html = fetch_fn(source_url, timeout)
        except Exception as exc:
            summary.failed_count += 1
            summary.failures.append(
                {
                    "id": sid,
                    "country": country,
                    "url": redact_url(source_url),
                    "error": redact_text(str(exc)),
                }
            )
            continue

        lines = strip_html_text(raw_html)
        new_hash = hash_lines(lines)
        prev = latest_sources.get(sid)

        if prev is None:
            latest_sources[sid] = {
                "country": country,
                "source_url": redact_url(source_url),
                "sha256": new_hash,
                "checked_on": today,
                "changed_on": None,
                "text_lines": lines,
            }
            continue

        old_hash = str(prev.get("sha256") or "")
        if old_hash == new_hash:
            prev["checked_on"] = today
            continue

        old_lines = list(prev.get("text_lines") or [])
        changed_lines = _diff_changed_lines(old_lines, lines)
        changes_by_country.setdefault(country, []).append(
            {
                "id": sid,
                "url": redact_url(source_url),
                "old_hash": old_hash,
                "new_hash": new_hash,
                "changed_lines": changed_lines,
            }
        )
        latest_sources[sid] = {
            "country": country,
            "source_url": redact_url(source_url),
            "sha256": new_hash,
            "checked_on": today,
            "changed_on": today,
            "text_lines": lines,
        }
        country_rec = latest_countries.setdefault(country, {"newest_change_date": today, "changed_sources": []})
        country_rec["newest_change_date"] = max(str(country_rec.get("newest_change_date") or today), today)
        prior_ids = set(country_rec.get("changed_sources") or [])
        prior_ids.add(sid)
        country_rec["changed_sources"] = sorted(prior_ids)

        summary.changed_count += 1
        summary.changed_ids.append(sid)
        if country not in summary.changed_countries:
            summary.changed_countries.append(country)

    for country, new_changes in sorted(changes_by_country.items()):
        country_dir = watch_dir / country
        country_dir.mkdir(parents=True, exist_ok=True)
        dated_path = country_dir / f"{today}.json"
        existing_changes: List[Dict[str, Any]] = []
        if dated_path.is_file():
            existing_payload = json.loads(dated_path.read_text(encoding="utf-8"))
            if isinstance(existing_payload, dict) and isinstance(existing_payload.get("changes"), list):
                existing_changes = list(existing_payload["changes"])
        merged_by_id = {c["id"]: c for c in existing_changes if isinstance(c, dict) and "id" in c}
        for c in new_changes:
            merged_by_id[c["id"]] = c
        payload = {
            "country": country,
            "date": today,
            "changes": list(merged_by_id.values()),
        }
        dated_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        summary.written_files.append(str(dated_path))

    if summary.checked_count > 0 or (watch_dir / "latest.json").is_file():
        watch_dir.mkdir(parents=True, exist_ok=True)
        latest["updated_on"] = today
        (watch_dir / "latest.json").write_text(json.dumps(latest, indent=2) + "\n", encoding="utf-8")

    return summary


def _format_summary_lines(summary: WatchSummary) -> List[str]:
    lines = [
        f"Source watch: checked={summary.checked_count} changed={summary.changed_count} failed={summary.failed_count}"
    ]
    if summary.changed_ids:
        lines.append("Changed sources: " + ", ".join(summary.changed_ids))
    if summary.failures:
        lines.append("Unreachable/error sources (will retry tomorrow):")
        for f in summary.failures:
            lines.append(f"- {f['id']} ({f['country']}): {f['url']} -> {f['error']}")
    return lines


def main(
    argv: Optional[List[str]] = None,
    fetcher: Optional[Callable[[str, float], str]] = None,
) -> int:
    """CLI entrypoint that never returns a failing exit code on transient source errors."""
    parser = argparse.ArgumentParser(description="Daily watch for statutory sources in sources.lock.json")
    parser.add_argument("--lock", type=Path, default=DEFAULT_LOCK_PATH)
    parser.add_argument("--watch-dir", type=Path, default=DEFAULT_WATCH_DIR)
    parser.add_argument("--date", default=None, help="Override UTC date YYYY-MM-DD (for deterministic testing)")
    parser.add_argument("--timeout", type=float, default=15.0)
    args = parser.parse_args(argv)

    summary = run_watch(
        lock_path=args.lock,
        watch_dir=args.watch_dir,
        fetcher=fetcher,
        today_str=args.date,
        timeout=args.timeout,
    )
    report_lines = _format_summary_lines(summary)
    print("\n".join(report_lines))

    summary_file = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_file:
        with open(summary_file, "a", encoding="utf-8") as fh:
            fh.write("## Daily Source Watch\n\n" + "\n".join(report_lines) + "\n")

    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with open(output_file, "a", encoding="utf-8") as fh:
            fh.write(f"changed_count={summary.changed_count}\n")
            fh.write(f"changed_countries={','.join(summary.changed_countries)}\n")
            fh.write(f"changed_ids={','.join(summary.changed_ids)}\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
