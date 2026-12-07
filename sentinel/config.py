"""Configuration and policy definitions for database failover and health governance."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_timezone(timezone_name: Optional[str] = None) -> tzinfo:
    """Resolve an explicit IANA timezone name or fall back to the active system timezone."""
    if timezone_name is None:
        local_tz = datetime.now().astimezone().tzinfo
        return local_tz if local_tz is not None else ZoneInfo("UTC")
    if not isinstance(timezone_name, str) or not timezone_name.strip():
        raise ValueError("Unknown timezone: empty timezone string")
    try:
        return ZoneInfo(timezone_name.strip())
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Unknown timezone: {timezone_name}") from exc


@dataclass(frozen=True)
class RuntimeSettings:
    """Runtime country and timezone settings defaulting to local system timezone."""

    country: str = field(default="default", compare=False)
    timezone: Optional[str] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self.country, str) or not self.country.strip():
            raise ValueError("country must be a non-empty string")
        resolve_timezone(self.timezone)

    @property
    def tzinfo(self) -> tzinfo:
        return resolve_timezone(self.timezone)

    @classmethod
    def from_env(
        cls,
        default_country: str = "default",
        default_timezone: Optional[str] = None,
    ) -> "RuntimeSettings":
        """Read country and timezone from SENTINEL_COUNTRY / SENTINEL_TIMEZONE settings."""
        country = os.environ.get("SENTINEL_COUNTRY", default_country)
        timezone = os.environ.get("SENTINEL_TIMEZONE") or default_timezone
        return cls(country=country, timezone=timezone)


@dataclass(frozen=True)
class FailoverPolicy:
    """Thresholds and constraints for evaluating primary health and replica promotion viability."""

    max_replication_lag_seconds: float = 5.0
    max_connection_utilization_pct: float = 85.0
    max_transaction_log_used_pct: float = 90.0
    min_healthy_replicas: int = 1
    max_deadlocks_per_minute: int = 5
    require_strict_quorum: bool = True
    country: str = field(default="default", compare=False)
    timezone: Optional[str] = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.max_replication_lag_seconds < 0:
            raise ValueError("max_replication_lag_seconds cannot be negative")
        if not (0.0 <= self.max_connection_utilization_pct <= 100.0):
            raise ValueError("max_connection_utilization_pct must be between 0.0 and 100.0")
        if not (0.0 <= self.max_transaction_log_used_pct <= 100.0):
            raise ValueError("max_transaction_log_used_pct must be between 0.0 and 100.0")
        if self.min_healthy_replicas < 1:
            raise ValueError("min_healthy_replicas must be at least 1")
        if self.max_deadlocks_per_minute < 0:
            raise ValueError("max_deadlocks_per_minute cannot be negative")
        if not isinstance(self.country, str) or not self.country.strip():
            raise ValueError("country must be a non-empty string")
        resolve_timezone(self.timezone)

    @classmethod
    def from_country(
        cls,
        country: Optional[str] = None,
        timezone: Optional[str] = None,
    ) -> "FailoverPolicy":
        """Build a FailoverPolicy from operational_defaults inside packs/<country>/rules.json."""
        from .country_pack import check_pack_freshness, load_country_pack

        settings = RuntimeSettings(
            country=country if country is not None else os.environ.get("SENTINEL_COUNTRY", "default"),
            timezone=timezone if timezone is not None else os.environ.get("SENTINEL_TIMEZONE"),
        )
        pack = load_country_pack(settings.country)
        check_pack_freshness(settings.country, timezone=settings.timezone)
        defaults = pack.get("operational_defaults") or {}
        return cls(
            max_replication_lag_seconds=float(defaults.get("max_replication_lag_seconds", 5.0)),
            max_connection_utilization_pct=float(defaults.get("max_connection_utilization_pct", 85.0)),
            max_transaction_log_used_pct=float(defaults.get("max_transaction_log_used_pct", 90.0)),
            min_healthy_replicas=int(defaults.get("min_healthy_replicas", 1)),
            max_deadlocks_per_minute=int(defaults.get("max_deadlocks_per_minute", 5)),
            require_strict_quorum=bool(defaults.get("require_strict_quorum", True)),
            country=pack["country"],
            timezone=settings.timezone,
        )
