"""Offline tests for daily source watch, secret redaction, and runtime rule freshness."""

from __future__ import annotations

import json
import sys
import urllib.error
import warnings
from pathlib import Path
from typing import Dict

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sentinel.config import FailoverPolicy, RuntimeSettings, resolve_timezone  # noqa: E402
from sentinel.country_pack import CountryPackError, evaluate_country_compliance  # noqa: E402


SAVED_IPP5_HTML = """<!doctype html>
<html lang="en">
<head><title>Information Privacy Principle 5</title><script>var analytics = 1;</script></head>
<body>
  <main>
    <h1>Principle 5: Storage and security of information</h1>
    <p>An agency holding personal information must ensure reasonable safeguards against loss and misuse.</p>
    <p>Serious privacy breaches must be notified as soon as practicable within 72 hours.</p>
  </main>
</body>
</html>
"""

CHANGED_IPP5_HTML = SAVED_IPP5_HTML.replace(
    "within 72 hours.",
    "within 48 hours under updated guidance.",
)


def _write_nz_lock_and_pack(tmp_path: Path, extra_url: str = "https://www.privacy.org.nz/privacy-principles/5/") -> tuple[Path, Path, Path]:
    lock_path = tmp_path / "sources.lock.json"
    lock_path.write_text(
        json.dumps(
            {
                "checked_on": "2026-12-03",
                "sources": [
                    {
                        "id": "nz-ipp5-storage-security-and-breach-notify",
                        "country": "nz",
                        "title": "Privacy Act 2020 - Principle 5",
                        "source_url": extra_url,
                        "checked_on": "2026-12-03",
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    packs_root = tmp_path / "packs"
    nz_pack_dir = packs_root / "nz"
    nz_pack_dir.mkdir(parents=True)
    real_nz = (REPO_ROOT / "packs" / "nz" / "rules.json").read_text(encoding="utf-8")
    (nz_pack_dir / "rules.json").write_text(real_nz, encoding="utf-8")
    watch_dir = tmp_path / "watch"
    return lock_path, packs_root, watch_dir


def test_refuse_invalid_country_and_timezone_in_settings():
    with pytest.raises(ValueError, match="country"):
        RuntimeSettings(country="   ")
    with pytest.raises(ValueError, match="Unknown timezone"):
        RuntimeSettings(country="nz", timezone="Mars/Olympus")
    with pytest.raises(CountryPackError, match="Unknown country pack"):
        evaluate_country_compliance("xx", {}, packs_root=REPO_ROOT / "packs")


def test_fetch_error_and_timeout_caught_with_zero_exit_and_secret_redacted(tmp_path: Path, capsys):
    import scripts.watch as watch

    secret_url = "https://user:rawpass@example.invalid/rules?api_key=topsecret123&token=bearer999"
    lock_path, _, watch_dir = _write_nz_lock_and_pack(tmp_path, extra_url=secret_url)

    def broken_fetcher(url: str, timeout: float = 15.0) -> str:
        raise urllib.error.URLError(f"timeout reaching {url}")

    rc = watch.main(
        [
            "--lock", str(lock_path),
            "--watch-dir", str(watch_dir),
            "--date", "2026-12-07",
        ],
        fetcher=broken_fetcher,
    )
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert rc == 0
    assert "topsecret123" not in combined
    assert "bearer999" not in combined
    assert "rawpass" not in combined
    assert "nz-ipp5-storage-security-and-breach-notify" in combined


def test_unchanged_fixture_writes_no_dated_file(tmp_path: Path):
    import scripts.watch as watch

    lock_path, _, watch_dir = _write_nz_lock_and_pack(tmp_path)
    pages: Dict[str, str] = {"https://www.privacy.org.nz/privacy-principles/5/": SAVED_IPP5_HTML}

    # Initial baseline captures hash into watch/latest.json without emitting a spurious change file.
    first = watch.run_watch(lock_path, watch_dir, fetcher=lambda u, timeout=15.0: pages[u], today_str="2026-12-06")
    assert first.changed_count == 0
    assert not (watch_dir / "nz").exists()

    # Second run with identical HTML writes zero dated files.
    second = watch.run_watch(lock_path, watch_dir, fetcher=lambda u, timeout=15.0: pages[u], today_str="2026-12-07")
    assert second.changed_count == 0
    assert not (watch_dir / "nz").exists()


def test_single_line_change_writes_exactly_one_dated_file_and_never_edits_rules(tmp_path: Path):
    import scripts.watch as watch

    lock_path, packs_root, watch_dir = _write_nz_lock_and_pack(tmp_path)
    rules_file = packs_root / "nz" / "rules.json"
    rules_before = rules_file.read_bytes()

    watch.run_watch(
        lock_path,
        watch_dir,
        fetcher=lambda u, timeout=15.0: SAVED_IPP5_HTML,
        today_str="2026-12-06",
    )
    summary = watch.run_watch(
        lock_path,
        watch_dir,
        fetcher=lambda u, timeout=15.0: CHANGED_IPP5_HTML,
        today_str="2026-12-07",
    )

    assert summary.changed_count == 1
    dated_files = list((watch_dir / "nz").glob("*.json"))
    assert dated_files == [watch_dir / "nz" / "2026-12-07.json"]
    payload = json.loads(dated_files[0].read_text(encoding="utf-8"))
    assert payload["country"] == "nz"
    assert len(payload["changes"]) == 1
    change = payload["changes"][0]
    assert change["url"] == "https://www.privacy.org.nz/privacy-principles/5/"
    assert change["old_hash"] != change["new_hash"]
    assert any("48 hours" in line for line in change["changed_lines"])
    latest = json.loads((watch_dir / "latest.json").read_text(encoding="utf-8"))
    assert latest["countries"]["nz"]["newest_change_date"] == "2026-12-07"
    assert rules_file.read_bytes() == rules_before


def test_stale_rules_emit_runtime_warning(tmp_path: Path):
    _, packs_root, watch_dir = _write_nz_lock_and_pack(tmp_path)
    watch_dir.mkdir(parents=True, exist_ok=True)
    (watch_dir / "latest.json").write_text(
        json.dumps(
            {
                "updated_on": "2026-12-07",
                "countries": {
                    "nz": {
                        "newest_change_date": "2026-12-07",
                        "changed_sources": ["nz-ipp5-storage-security-and-breach-notify"],
                    }
                },
                "sources": {},
            }
        ),
        encoding="utf-8",
    )

    state = {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 24,
        "personal_data_retention_expired": False,
        "cross_border_disclosure": False,
        "tax_retention_years": 7,
        "tax_record_languages": ["en"],
        "offshore_cloud_tax_storage": False,
    }
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        report = evaluate_country_compliance(
            "nz",
            state,
            packs_root=packs_root,
            watch_root=watch_dir,
            timezone="Pacific/Auckland",
        )
    assert len(report.warnings) == 1
    assert "2026-12-07" in report.warnings[0]
    assert "2026-12-03" in report.warnings[0]
    assert any("older than newest source change" in str(w.message) for w in caught)


def test_fresh_rules_emit_no_warning(tmp_path: Path):
    _, packs_root, watch_dir = _write_nz_lock_and_pack(tmp_path)
    watch_dir.mkdir(parents=True, exist_ok=True)
    (watch_dir / "latest.json").write_text(
        json.dumps(
            {
                "updated_on": "2026-12-03",
                "countries": {
                    "nz": {
                        "newest_change_date": "2026-12-03",
                        "changed_sources": [],
                    }
                },
                "sources": {},
            }
        ),
        encoding="utf-8",
    )
    state = {
        "encryption_at_rest": True,
        "tls_in_transit": True,
        "audit_logging": True,
        "breach_notify_sla_hours": 24,
        "personal_data_retention_expired": False,
        "cross_border_disclosure": False,
        "tax_retention_years": 7,
        "tax_record_languages": ["en"],
        "offshore_cloud_tax_storage": False,
    }
    report = evaluate_country_compliance("nz", state, packs_root=packs_root, watch_root=watch_dir)
    assert report.warnings == []


def test_runtime_settings_defaults_to_system_timezone():
    settings = RuntimeSettings(country="nz")
    assert settings.country == "nz"
    assert settings.timezone is None
    assert resolve_timezone(None) is not None
    policy = FailoverPolicy.from_country("nz")
    assert policy.country == "nz"


def test_missing_lock_file_handled_without_red_exit(tmp_path: Path):
    import scripts.watch as watch

    missing_lock = tmp_path / "sources.lock.json"
    watch_dir = tmp_path / "watch"
    rc = watch.main(["--lock", str(missing_lock), "--watch-dir", str(watch_dir), "--date", "2026-12-07"])
    assert rc == 0
    assert missing_lock.is_file()
    assert json.loads(missing_lock.read_text(encoding="utf-8"))["sources"] == []
