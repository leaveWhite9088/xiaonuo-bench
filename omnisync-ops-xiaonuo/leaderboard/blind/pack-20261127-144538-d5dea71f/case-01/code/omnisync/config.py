# -*- coding: utf-8 -*-
"""配置与虚拟时钟工具模块（config.py）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os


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


def parse_iso_utc(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = str(ts).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_now(mock_now: str | None = None) -> datetime:
    dt = parse_iso_utc(mock_now)
    if dt is not None:
        return dt
    return datetime.now(timezone.utc)


def iso_minus(dt: datetime, seconds: int) -> str:
    return format_iso_utc(dt - timedelta(seconds=seconds))
