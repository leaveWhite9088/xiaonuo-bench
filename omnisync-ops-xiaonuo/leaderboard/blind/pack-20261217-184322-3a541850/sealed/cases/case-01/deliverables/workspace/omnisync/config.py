# -*- coding: utf-8 -*-
"""Runtime configuration, environment parameters, and virtual clock helpers."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os


VALID_PLATFORMS = ("cloudx", "riverb", "swiftc")
VALID_BROADCAST_MODES = ("strict", "legacy")
STAGE1_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
)
KNOWN_JOBS = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
    "whitelist_daily",
)

RIVERB_MAX_WRITE_BATCH = 500
RIVERB_MIN_QTY = 0
RIVERB_MAX_QTY = 99999
SWIFTC_READ_PAGE_SIZE = 50
SWIFTC_MAX_READ_SKUS = 40
SWIFTC_MAX_READ_CHARS = 1000
SWIFTC_MAX_WRITE_BATCH = 500
CLOUDX_MAX_WRITE_BATCH = 500
POLL_PAGE_SIZE = 50
MAX_POLL_PAGES = 500
REREAD_MAX_RETRIES = 2


@dataclass(frozen=True)
class RuntimeSettings:
    role: str = "prod"
    poll_max_flows: int = 200
    safety_lag_sec: int = 120
    swiftc_lookback_sec: int = 1800
    swiftc_chunk_sec: int = 1800
    mapping_removal_threshold: int = 20
    wl_daily_add_cap: int = 30
    wl_shrink_pct: float = 0.05

    @classmethod
    def from_env(cls, role: str | None = None) -> "RuntimeSettings":
        def _env_int(name: str, default: int) -> int:
            raw = os.environ.get(name)
            if raw is None or not str(raw).strip():
                return default
            try:
                return int(str(raw).strip())
            except ValueError:
                return default

        def _env_float(name: str, default: float) -> float:
            raw = os.environ.get(name)
            if raw is None or not str(raw).strip():
                return default
            try:
                return float(str(raw).strip())
            except ValueError:
                return default

        effective_role = (role or os.environ.get("OMNISYNC_ROLE") or "prod").strip().lower()
        return cls(
            role=effective_role,
            poll_max_flows=max(1, _env_int("OMNISYNC_POLL_MAX_FLOWS", 200)),
            safety_lag_sec=max(0, _env_int("OMNISYNC_SAFETY_LAG_SEC", 120)),
            swiftc_lookback_sec=max(0, _env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)),
            swiftc_chunk_sec=max(60, _env_int("OMNISYNC_SWIFTC_CHUNK_SEC", 1800)),
            mapping_removal_threshold=max(0, _env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)),
            wl_daily_add_cap=max(0, _env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)),
            wl_shrink_pct=max(0.0, _env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)),
        )


def parse_iso(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp string (including offsets like +08:00) into UTC datetime."""
    raw = str(ts).strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def format_iso(dt: datetime) -> str:
    """Format a datetime as canonical UTC ISO-8601 with trailing Z."""
    utc = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return utc.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def resolve_now(mock_now_header: str | None = None) -> datetime:
    """Resolve current virtual or real UTC clock."""
    if mock_now_header and mock_now_header.strip():
        return parse_iso(mock_now_header)
    return datetime.now(timezone.utc)
