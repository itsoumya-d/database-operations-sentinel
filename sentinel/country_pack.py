"""Country pack loader and statutory compliance evaluator for database governance."""

from __future__ import annotations

import json
import os
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .config import resolve_timezone

PACKS_ROOT = Path(__file__).resolve().parent.parent / "packs"
WATCH_ROOT = Path(__file__).resolve().parent.parent / "watch"


class CountryPackError(ValueError):
    """Raised when a requested country pack is missing, empty, or malformed."""


@dataclass(frozen=True)
class CountryRuleResult:
    """Evaluation outcome for a single statutory or operational clause."""

    rule_id: str
    passed: bool
    source_url: str
    detail: str


@dataclass(frozen=True)
class CountryComplianceReport:
    """Aggregated compliance check results for a selected country pack."""

    country: str
    country_name: str
    checked_on: str
    passed: bool
    controls_passed: int
    controls_total: int
    clause_results: List[CountryRuleResult]
    warnings: List[str] = field(default_factory=list)


def list_countries(packs_root: Optional[Path] = None) -> List[str]:
    """Return sorted country codes with valid packs/<country>/rules.json files."""
    root = Path(packs_root) if packs_root is not None else PACKS_ROOT
    if not root.is_dir():
        return []
    return sorted(p.parent.name for p in root.glob("*/rules.json") if p.is_file())


def load_country_pack(
    country: str = "default",
    packs_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load rules JSON for the explicitly requested country; error loudly if unknown."""
    if not isinstance(country, str) or not country.strip():
        raise CountryPackError("Country code must be non-empty")
    code = country.strip().lower()
    root = Path(packs_root) if packs_root is not None else PACKS_ROOT
    pack_file = root / code / "rules.json"
    if not pack_file.is_file():
        available = list_countries(root)
        raise CountryPackError(
            f"Unknown country pack '{code}'. Available packs: {', '.join(available) or 'none'}"
        )
    data = json.loads(pack_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise CountryPackError(f"Malformed rules.json for country pack '{code}'")
    return data


def _eval_ipp5(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    reasons: List[str] = []
    if values.get("require_encryption_at_rest") and not state.get("encryption_at_rest", False):
        reasons.append("encryption_at_rest is disabled")
    if values.get("require_tls_in_transit") and not state.get("tls_in_transit", False):
        reasons.append("tls_in_transit is disabled")
    if values.get("require_audit_logging") and not state.get("audit_logging", False):
        reasons.append("audit_logging is disabled")
    max_hours = values.get("max_breach_notify_hours")
    sla_hours = state.get("breach_notify_sla_hours")
    if max_hours is not None and (sla_hours is None or sla_hours > max_hours):
        reasons.append(f"breach_notify_sla_hours ({sla_hours}) exceeds {max_hours}h")
    return (not reasons, "Safeguards and 72h breach readiness met" if not reasons else "; ".join(reasons))


def _eval_retention_limit(
    values: Dict[str, Any],
    state: Dict[str, Any],
    fail_msg: str = "Personal data held past lawful retention expiry (IPP 9)",
) -> tuple[bool, str]:
    if values.get("enforce_retention_expiry") and state.get("personal_data_retention_expired", False):
        return False, fail_msg
    return True, "No expired personal data retained"


def _eval_ipp9(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    return _eval_retention_limit(values, state, "Personal data held past lawful retention expiry (IPP 9)")


def _eval_sg_retention(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    return _eval_retention_limit(
        values,
        state,
        "Personal data retained beyond business or legal necessity (PDPA Retention Limitation)",
    )


def _eval_ipp12(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    if not state.get("cross_border_disclosure", False):
        return True, "No cross-border disclosure active"
    basis = str(state.get("cross_border_basis") or "").strip().lower()
    allowed = set(values.get("allowed_legal_bases") or [])
    if basis in allowed:
        return True, f"Cross-border basis verified: {basis}"
    return False, f"Cross-border disclosure lacks IPP 12 basis (got '{basis or 'none'}')"


def _eval_ird_records(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    reasons: List[str] = []
    min_years = int(values.get("min_tax_retention_years", 7))
    years = state.get("tax_records_retention_years", 0)
    if years < min_years:
        reasons.append(f"tax_records_retention_years ({years}) < {min_years}")
    lang = str(state.get("tax_record_language") or "").strip().lower()
    allowed_langs = {x.lower() for x in values.get("allowed_languages", ["en", "mi"])}
    if lang not in allowed_langs:
        reasons.append(f"tax_record_language '{lang}' not in {sorted(allowed_langs)}")
    storage = str(state.get("tax_storage_location") or "nz").strip().lower()
    if storage != "nz" and values.get("offshore_tax_record_approval_required") and not state.get("offshore_ird_approved", False):
        reasons.append("offshore/cloud tax record storage lacks IRD approval")
    return (not reasons, "IRD 7-year record keeping requirements met" if not reasons else "; ".join(reasons))


def _eval_default_lag(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    limit = float(values.get("max_replication_lag_seconds", 5.0))
    lag = float(state.get("replication_lag_seconds", 0.0))
    ok = lag <= limit
    return ok, f"replication_lag_seconds={lag} <= {limit}" if ok else f"lag {lag}s > {limit}s"


def _eval_default_pool(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    max_conn = float(values.get("max_connection_utilization_pct", 85.0))
    max_log = float(values.get("max_transaction_log_used_pct", 90.0))
    conn = float(state.get("connection_utilization_pct", 0.0))
    log_pct = float(state.get("transaction_log_used_pct", 0.0))
    ok = conn <= max_conn and log_pct <= max_log
    return ok, "Pool and log thresholds within bounds" if ok else f"conn={conn}% or log={log_pct}% exceeds bounds"


def _eval_security_controls(
    values: Dict[str, Any],
    state: Dict[str, Any],
    ok_msg: str = "UK GDPR security measures met",
) -> tuple[bool, str]:
    reasons: List[str] = []
    if values.get("require_encryption_at_rest") and not state.get("encryption_at_rest", False):
        reasons.append("encryption_at_rest is disabled")
    if values.get("require_tls_in_transit") and not state.get("tls_in_transit", False):
        reasons.append("tls_in_transit is disabled")
    if values.get("require_audit_logging") and not state.get("audit_logging", False):
        reasons.append("audit_logging is disabled")
    return (not reasons, ok_msg if not reasons else "; ".join(reasons))


def _eval_gb_security(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    return _eval_security_controls(values, state, "UK GDPR security measures met")


def _eval_sg_protection(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    return _eval_security_controls(values, state, "PDPA Protection Obligation security arrangements met")


def _eval_gb_breach_72h(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    max_hours = int(values.get("max_breach_notify_hours", 72))
    sla = state.get("breach_notify_sla_hours")
    if sla is None or sla > max_hours:
        return False, f"breach_notify_sla_hours ({sla}) exceeds {max_hours}h ICO SLA"
    return True, f"ICO breach notification readiness verified (<= {max_hours}h)"


def _eval_transfer_mechanisms(
    values: Dict[str, Any],
    state: Dict[str, Any],
    flag_key: str,
    no_transfer_msg: str,
    ok_prefix: str,
    fail_prefix: str,
) -> tuple[bool, str]:
    if not state.get(flag_key, False):
        return True, no_transfer_msg
    mech = str(state.get("transfer_mechanism") or "").strip().lower()
    allowed = {str(x).strip().lower() for x in (values.get("allowed_transfer_mechanisms") or [])}
    if mech in allowed:
        return True, f"{ok_prefix}: {mech}"
    return False, f"{fail_prefix} (got '{mech or 'none'}')"


def _eval_gb_transfers(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    return _eval_transfer_mechanisms(
        values,
        state,
        flag_key="restricted_transfer",
        no_transfer_msg="No restricted international transfer outside UK",
        ok_prefix="UK restricted transfer safeguard verified",
        fail_prefix="Restricted transfer lacks valid UK mechanism",
    )


def _eval_sg_transfers(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    return _eval_transfer_mechanisms(
        values,
        state,
        flag_key="cross_border_disclosure",
        no_transfer_msg="No cross-border transfer outside Singapore",
        ok_prefix="PDPA Transfer Limitation safeguard verified",
        fail_prefix="Cross-border transfer lacks PDPA comparable-protection mechanism",
    )


def _eval_gb_accounting_records(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    reasons: List[str] = []
    min_years = int(values.get("min_accounting_retention_years", 6))
    years = int(state.get("accounting_records_retention_years", 0))
    if years < min_years:
        reasons.append(f"accounting_records_retention_years ({years}) < {min_years}")
    if state.get("accounting_records_offsite", False) and values.get("require_companies_house_offsite_notice") and not state.get("companies_house_notified", False):
        reasons.append("offsite accounting records require Companies House notification")
    return (not reasons, "HMRC 6-year accounting record keeping verified" if not reasons else "; ".join(reasons))


def _eval_de_dpo(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify BDSG § 38(1) DPO appointment rule (>= 20 automated staff, Art. 35 DPIA, or commercial transfer)."""
    threshold = int(values.get("dpo_staff_threshold", 20))
    staff = int(state.get("automated_processing_staff", 0))
    dpia = bool(state.get("dpia_required", False))
    commercial = bool(state.get("commercial_data_transfer", False))
    must_appoint = (staff >= threshold) or dpia or commercial
    if must_appoint and not state.get("dpo_appointed", False):
        return (
            False,
            f"BDSG § 38(1) requires an appointed DPO (staff={staff}, dpia={dpia}, commercial={commercial})",
        )
    return True, f"BDSG § 38(1) DPO requirement satisfied (staff={staff}, appointed={bool(state.get('dpo_appointed', False))})"


def _eval_de_tax_records(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify AO § 147(3) retention tiers (10y/8y/6y) and AO § 146(2a)-(2b) tax storage residency."""
    reasons: List[str] = []
    checks = [
        ("books_retention_years", int(values.get("min_books_retention_years", 10))),
        ("booking_vouchers_retention_years", int(values.get("min_booking_vouchers_retention_years", 8))),
        ("business_letters_retention_years", int(values.get("min_business_letters_retention_years", 6))),
    ]
    for key, minimum in checks:
        actual = int(state.get(key, 0))
        if actual < minimum:
            reasons.append(f"{key} ({actual}) < {minimum}")
    location = str(state.get("tax_storage_location") or "de").strip().lower()
    allowed_locs = {x.lower() for x in (values.get("allowed_tax_locations") or ["de", "eu", "eea"])}
    if location not in allowed_locs and not state.get("finanzbehoerde_approved", False):
        reasons.append(f"non-EU/EEA tax storage location '{location}' lacks Finanzbehoerde approval")
    return (not reasons, "AO §§ 146-147 German tax record keeping verified" if not reasons else "; ".join(reasons))


def _eval_sg_breach_notify(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify PDPA 3-calendar-day (72h) SLA and >= 500 / significant-harm notification mandate."""
    reasons: List[str] = []
    max_hours = int(values.get("max_breach_notify_hours", 72))
    sla = state.get("breach_notify_sla_hours")
    if sla is None or sla > max_hours:
        reasons.append(f"breach_notify_sla_hours ({sla}) exceeds {max_hours}h (3 calendar days) PDPC SLA")
    scale_threshold = int(values.get("significant_scale_threshold", 500))
    affected = int(state.get("breach_affected_individuals", 0))
    significant_harm = bool(values.get("significant_harm_trigger", True)) and bool(
        state.get("breach_significant_harm", False)
    )
    notifiable = (affected >= scale_threshold) or significant_harm
    if notifiable and not state.get("pdpc_notified", False):
        reasons.append(
            f"Notifiable PDPA breach (affected={affected}, significant_harm={significant_harm}) lacks PDPC notification"
        )
    return (
        not reasons,
        f"PDPA breach notification readiness verified (<= {max_hours}h)" if not reasons else "; ".join(reasons),
    )


def _eval_sg_tax_records(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify IRAS 5-year YA retention and post-migration transaction retrievability."""
    reasons: List[str] = []
    min_years = int(values.get("min_tax_retention_years", 5))
    years = int(state.get("tax_records_retention_years", 0))
    if years < min_years:
        reasons.append(f"tax_records_retention_years ({years}) < {min_years}")
    if (
        values.get("require_migrated_records_retrievable", True)
        and state.get("accounting_software_migrated", False)
        and not state.get("prior_records_retrievable", False)
    ):
        reasons.append("migrated accounting software transactions must remain retrievable for >= 5 years")
    return (
        not reasons,
        f"IRAS {min_years}-year tax record keeping verified" if not reasons else "; ".join(reasons),
    )


def _eval_in_dpdp_safeguards(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify DPDP Act 2023 s.8(5) reasonable security safeguards."""
    return _eval_security_controls(values, state, "DPDP s.8(5) reasonable security safeguards met")


def _eval_in_certin_70b(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify CERT-In 2022 Directions: 6h reporting, 180d Indian log retention, and NIC/NPL NTP sync."""
    reasons: List[str] = []
    max_hours = int(values.get("max_certin_notify_hours", 6))
    sla = state.get("certin_notify_sla_hours")
    if sla is None or sla > max_hours:
        reasons.append(f"certin_notify_sla_hours ({sla}) exceeds {max_hours}h CERT-In SLA")
    min_days = int(values.get("min_log_retention_days", 180))
    days = int(state.get("ict_log_retention_days", 0))
    if days < min_days:
        reasons.append(f"ict_log_retention_days ({days}) < {min_days}d")
    if values.get("require_logs_in_india", True) and not state.get("logs_stored_in_india", False):
        reasons.append("ICT logs must be maintained within Indian jurisdiction")
    if values.get("require_nic_npl_ntp_sync", True) and not state.get("ntp_synced_to_nic_or_npl", False):
        reasons.append("ICT clocks must synchronize to NIC/NPL-traceable NTP servers")
    return (not reasons, "CERT-In 6h reporting and 180d log retention verified" if not reasons else "; ".join(reasons))


def _eval_in_dpdp_retention(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify DPDP Act 2023 s.8(7) erasure on withdrawal/purpose cessation across Data Processors."""
    ok, msg = _eval_retention_limit(
        values,
        state,
        "Personal data retained after consent withdrawal or purpose end (DPDP s.8(7))",
    )
    reasons: List[str] = [] if ok else [msg]
    if values.get("cascade_erasure_to_processors", True) and not state.get("processor_erasure_cascaded", False):
        reasons.append("Data Processor erasure cascade is not enabled (DPDP s.8(7)(b))")
    return (not reasons, "DPDP s.8(7) erasure controls met" if not reasons else "; ".join(reasons))


def _eval_in_dpdp_transfer(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify DPDP Act 2023 s.16 Central Government restricted-jurisdiction blocklist."""
    if not state.get("cross_border_disclosure", False):
        return True, "No cross-border transfer outside India"
    dest = str(state.get("destination_country") or "").strip().lower()
    restricted = {str(x).strip().lower() for x in (state.get("restricted_countries") or [])}
    if dest and dest in restricted:
        return False, f"Cross-border transfer to Central Govt restricted destination '{dest}' blocked (DPDP s.16)"
    return True, f"Cross-border transfer destination '{dest or 'unspecified'}' permitted under DPDP s.16"


def _eval_in_rbi_payment_storage(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify RBI/2017-18/153 India-only payment data storage and 24h foreign-leg return rule."""
    if not state.get("handles_payment_system_data", False):
        return True, "System does not process RBI-regulated payment system data"
    reasons: List[str] = []
    if values.get("india_only_payment_storage", True) and not state.get("payment_data_stored_in_india", False):
        reasons.append("Payment system data must be stored in a system only in India (RBI/2017-18/153)")
    if state.get("foreign_leg_processed", False):
        max_h = int(values.get("max_foreign_processing_return_hours", 24))
        ret_h = int(state.get("foreign_return_hours", max_h + 1))
        if ret_h > max_h:
            reasons.append(f"foreign_return_hours ({ret_h}) exceeds {max_h}h RBI return limit")
        if values.get("require_foreign_copy_deleted", True) and not state.get("foreign_copy_deleted", False):
            reasons.append("Foreign-leg payment data must be deleted abroad after processing")
    return (not reasons, "RBI payment data localisation requirements verified" if not reasons else "; ".join(reasons))


def _eval_nl_breach_register(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify AP 72h data breach SLA and mandatory internal breach register entry."""
    reasons: List[str] = []
    max_hours = int(values.get("max_breach_notify_hours", 72))
    sla = state.get("breach_notify_sla_hours")
    if sla is None or sla > max_hours:
        reasons.append(f"breach_notify_sla_hours ({sla}) exceeds {max_hours}h AP SLA")
    if (
        values.get("require_internal_breach_register", True)
        and state.get("breach_occurred", False)
        and not state.get("breach_register_logged", False)
    ):
        reasons.append("Data breach must be recorded in internal data breach register (AVG Art. 33(5))")
    return (
        not reasons,
        f"AP breach notification (<= {max_hours}h) and register controls met" if not reasons else "; ".join(reasons),
    )


def _eval_nl_dpia(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify AP/AVG Art. 35 pre-processing DPIA (GEB) and Art. 36 prior consultation."""
    if not state.get("high_risk_processing", False):
        return True, "No high-risk processing requiring a DPIA under AVG Art. 35"
    reasons: List[str] = []
    if values.get("require_dpia_for_high_risk", True) and not state.get("dpia_completed", False):
        reasons.append("High-risk processing requires a completed DPIA (GEB) before start")
    if (
        values.get("require_prior_consultation_on_residual_risk", True)
        and state.get("dpia_residual_high_risk", False)
        and not state.get("ap_prior_consultation_done", False)
    ):
        reasons.append("Unmitigated high risk after DPIA requires AP prior consultation")
    return (not reasons, "AVG Art. 35/36 DPIA and AP consultation controls met" if not reasons else "; ".join(reasons))


def _eval_nl_tax_records(values: Dict[str, Any], state: Dict[str, Any]) -> tuple[bool, str]:
    """Verify Dutch RVO/Tax Administration 7y/10y retention and digital program accessibility."""
    reasons: List[str] = []
    special = bool(state.get("immovable_property_records", False) or state.get("eu_oss_union_scheme", False))
    min_years = int(values.get("min_special_retention_years", 10) if special else values.get("min_tax_retention_years", 7))
    years = int(state.get("tax_records_retention_years", 0))
    if years < min_years:
        reasons.append(f"tax_records_retention_years ({years}) < {min_years}")
    if (
        values.get("require_digital_files_and_programs_accessible", True)
        and not state.get("digital_files_and_programs_accessible", False)
    ):
        reasons.append("Digital files and associated programs must remain accessible (printouts alone are non-compliant)")
    return (
        not reasons,
        f"Netherlands tax retention ({min_years}y) and digital accessibility verified" if not reasons else "; ".join(reasons),
    )


_EVALUATORS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], tuple[bool, str]]] = {
    "nz-ipp5-storage-security-and-breach-notify": _eval_ipp5,
    "nz-ipp9-retention-limit": _eval_ipp9,
    "nz-ipp12-cross-border-disclosure": _eval_ipp12,
    "nz-ird-tax-record-keeping": _eval_ird_records,
    "gb-ukgdpr-security-controls": _eval_gb_security,
    "gb-ukgdpr-breach-72h": _eval_gb_breach_72h,
    "gb-ukgdpr-storage-limitation": _eval_ipp9,
    "gb-ukgdpr-restricted-transfers": _eval_gb_transfers,
    "gb-hmrc-company-accounting-records": _eval_gb_accounting_records,
    "de-gdpr-art32-security-controls": _eval_gb_security,
    "de-gdpr-art33-breach-72h": _eval_gb_breach_72h,
    "de-gdpr-art5-storage-limitation": _eval_ipp9,
    "de-gdpr-ch5-third-country-transfers": _eval_gb_transfers,
    "de-bdsg-38-dpo-threshold": _eval_de_dpo,
    "de-ao-147-tax-record-keeping": _eval_de_tax_records,
    "nl-avg-art32-security-controls": _eval_gb_security,
    "nl-avg-art33-breach-72h-register": _eval_nl_breach_register,
    "nl-avg-art5-storage-limitation": _eval_ipp9,
    "nl-avg-ch5-third-country-transfers": _eval_gb_transfers,
    "nl-avg-art35-dpia-precheck": _eval_nl_dpia,
    "nl-awr-tax-record-keeping": _eval_nl_tax_records,
    "sg-pdpa-protection-obligation": _eval_sg_protection,
    "sg-pdpa-breach-notification": _eval_sg_breach_notify,
    "sg-pdpa-retention-limitation": _eval_sg_retention,
    "sg-pdpa-transfer-limitation": _eval_sg_transfers,
    "sg-iras-tax-record-keeping": _eval_sg_tax_records,
    "in-dpdp-s8-5-security-safeguards": _eval_in_dpdp_safeguards,
    "in-certin-70b-incident-6h-and-logs-180d": _eval_in_certin_70b,
    "in-dpdp-s8-7-erasure-retention-limit": _eval_in_dpdp_retention,
    "in-dpdp-s16-cross-border-transfer": _eval_in_dpdp_transfer,
    "in-rbi-payment-data-storage": _eval_in_rbi_payment_storage,
    "default-ha-replication-lag-sla": _eval_default_lag,
    "default-ha-pool-and-log-bounds": _eval_default_pool,
}


def check_pack_freshness(
    country: Optional[str] = None,
    packs_root: Optional[Path] = None,
    watch_root: Optional[Path] = None,
    timezone: Optional[str] = None,
) -> List[str]:
    """Warn if packs/<country>/rules.json is older than the newest source change in watch/latest.json."""
    selected_country = country if country is not None else os.environ.get("SENTINEL_COUNTRY", "default")
    selected_tz = timezone if timezone is not None else os.environ.get("SENTINEL_TIMEZONE")
    tz = resolve_timezone(selected_tz)
    tz_label = selected_tz.strip() if selected_tz else str(tz)

    pack = load_country_pack(selected_country, packs_root=packs_root)
    wroot = Path(watch_root) if watch_root is not None else WATCH_ROOT
    latest_file = wroot / "latest.json"
    if not latest_file.is_file():
        return []

    latest = json.loads(latest_file.read_text(encoding="utf-8"))
    if not isinstance(latest, dict):
        return []

    code = pack["country"].lower()
    countries_map = latest.get("countries") or {}
    country_rec = countries_map.get(code) if isinstance(countries_map, dict) else None
    newest_str = ""
    changed_sources: List[str] = []
    if isinstance(country_rec, dict) and country_rec.get("newest_change_date"):
        newest_str = str(country_rec["newest_change_date"])
        changed_sources = [str(s) for s in (country_rec.get("changed_sources") or [])]

    sources_map = latest.get("sources") or {}
    if isinstance(sources_map, dict):
        for sid, rec in sources_map.items():
            if not isinstance(rec, dict):
                continue
            if str(rec.get("country") or "").lower() != code:
                continue
            changed_on = rec.get("changed_on")
            if changed_on and str(changed_on) > newest_str:
                newest_str = str(changed_on)
            if changed_on and sid not in changed_sources and str(changed_on) == newest_str:
                changed_sources.append(str(sid))

    if not newest_str or not pack.get("checked_on"):
        return []

    pack_date = date.fromisoformat(str(pack["checked_on"]))
    newest_date = date.fromisoformat(newest_str)
    if newest_date > pack_date:
        local_today = datetime.now(tz).date().isoformat()
        src_hint = f" ({', '.join(sorted(set(changed_sources)))})" if changed_sources else ""
        msg = (
            f"Rules for country '{code}' (checked_on={pack_date.isoformat()}) are older than newest source change "
            f"({newest_date.isoformat()}){src_hint} [tz={tz_label}, today={local_today}]"
        )
        warnings.warn(msg, UserWarning, stacklevel=2)
        return [msg]
    return []


def evaluate_country_compliance(
    country: str,
    state: Dict[str, Any],
    packs_root: Optional[Path] = None,
    watch_root: Optional[Path] = None,
    timezone: Optional[str] = None,
) -> CountryComplianceReport:
    """Evaluate telemetry/governance state against every clause in the selected country pack."""
    pack = load_country_pack(country, packs_root=packs_root)
    freshness_warnings = check_pack_freshness(
        pack["country"],
        packs_root=packs_root,
        watch_root=watch_root,
        timezone=timezone,
    )
    results: List[CountryRuleResult] = []
    for rule in pack["rules"]:
        rid = rule["id"]
        fn = _EVALUATORS.get(rid)
        if fn is None:
            raise CountryPackError(f"No evaluator registered for rule '{rid}'")
        ok, detail = fn(rule.get("values") or {}, state)
        results.append(
            CountryRuleResult(
                rule_id=rid,
                passed=ok,
                source_url=rule["source_url"],
                detail=detail,
            )
        )
    passed_count = sum(1 for r in results if r.passed)
    return CountryComplianceReport(
        country=pack["country"],
        country_name=pack["country_name"],
        checked_on=pack["checked_on"],
        passed=(passed_count == len(results)),
        controls_passed=passed_count,
        controls_total=len(results),
        clause_results=results,
        warnings=freshness_warnings,
    )
