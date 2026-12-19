# -*- coding: utf-8 -*-
"""配置常量、环境变量与时间/ID 工具。"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
import uuid


VALID_PLATFORMS = ("cloudx", "riverb", "swiftc")
VALID_BROADCAST_MODES = ("strict", "legacy")
STAGE1_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
)
ALL_JOBS = STAGE1_JOBS + ("whitelist_daily",)


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def poll_max_flows() -> int:
    return env_int("OMNISYNC_POLL_MAX_FLOWS", 200)


def safety_lag_sec() -> int:
    return env_int("OMNISYNC_SAFETY_LAG_SEC", 120)


def swiftc_lookback_sec() -> int:
    return env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)


def mapping_removal_threshold() -> int:
    return env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)


def wl_daily_add_cap() -> int:
    return env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)


def wl_shrink_pct() -> float:
    return env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)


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


def now_utc_iso(mock_now: str | None = None) -> str:
    return format_iso_utc(parse_iso_utc(mock_now))


def gen_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def stable_fingerprint(items: list[str]) -> str:
    payload = "|".join(sorted(set(items))).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:12]
