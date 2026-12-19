# -*- coding: utf-8 -*-
"""OmniSync 配置与虚拟时钟工具。"""
from __future__ import annotations

import os
from datetime import datetime, timezone


def get_env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    try:
        return int(val)
    except ValueError:
        return default


def get_env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    try:
        return float(val)
    except ValueError:
        return default


def poll_max_flows() -> int:
    return get_env_int("OMNISYNC_POLL_MAX_FLOWS", 200)


def safety_lag_sec() -> int:
    return get_env_int("OMNISYNC_SAFETY_LAG_SEC", 120)


def swiftc_lookback_sec() -> int:
    return get_env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)


def mapping_removal_threshold() -> int:
    return get_env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)


def wl_daily_add_cap() -> int:
    return get_env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)


def wl_shrink_pct() -> float:
    return get_env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)


def parse_iso_utc(ts: str | None) -> datetime:
    if not ts:
        return datetime.now(timezone.utc)
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_utc(mock_now: str | None = None) -> datetime:
    if mock_now:
        return parse_iso_utc(mock_now)
    return datetime.now(timezone.utc)
