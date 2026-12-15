# -*- coding: utf-8 -*-
"""Configuration, environment overrides, and UTC time helpers for OmniSync."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from typing import Any

KNOWN_PLATFORMS = ("cloudx", "riverb", "swiftc")
KNOWN_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)

RIVERB_WRITE_BATCH_LIMIT = 500
DEFAULT_PAGE_SIZE = 50


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def get_poll_max_flows() -> int:
    return max(1, env_int("OMNISYNC_POLL_MAX_FLOWS", 200))


def get_safety_lag_sec() -> int:
    return max(0, env_int("OMNISYNC_SAFETY_LAG_SEC", 120))


def get_swiftc_lookback_sec() -> int:
    return max(0, env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800))


def get_mapping_removal_threshold() -> int:
    return max(0, env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20))


def get_wl_daily_add_cap() -> int:
    return max(0, env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30))


def get_wl_shrink_pct() -> float:
    return max(0.0, env_float("OMNISYNC_WL_SHRINK_PCT", 0.05))


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        # Fallback for date-only strings or space-separated timestamps
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                dt = None  # type: ignore[assignment]
        if dt is None:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def effective_now(mock_now: str | None = None) -> datetime:
    parsed = parse_iso(mock_now)
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc)


def ensure_utc_iso(mock_now: str | None = None) -> str:
    return to_iso(effective_now(mock_now)) or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def json_safe(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return to_iso(obj)
    return obj


__all__ = [
    "KNOWN_PLATFORMS",
    "KNOWN_JOBS",
    "RIVERB_WRITE_BATCH_LIMIT",
    "DEFAULT_PAGE_SIZE",
    "get_poll_max_flows",
    "get_safety_lag_sec",
    "get_swiftc_lookback_sec",
    "get_mapping_removal_threshold",
    "get_wl_daily_add_cap",
    "get_wl_shrink_pct",
    "parse_iso",
    "to_iso",
    "effective_now",
    "ensure_utc_iso",
    "timedelta",
    "timezone",
]
