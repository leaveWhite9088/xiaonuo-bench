# -*- coding: utf-8 -*-
"""Configuration helpers, environment variables, UTC clock, and numeric normalization utilities."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import math
import os
from typing import Any


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        return default


def poll_max_flows() -> int:
    return max(1, env_int("OMNISYNC_POLL_MAX_FLOWS", 200))


def safety_lag_sec() -> int:
    return max(0, env_int("OMNISYNC_SAFETY_LAG_SEC", 120))


def swiftc_lookback_sec() -> int:
    return max(0, env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800))


def mapping_removal_threshold() -> int:
    return max(0, env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20))


def wl_daily_add_cap() -> int:
    return max(0, env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30))


def wl_shrink_pct() -> float:
    return max(0.0, env_float("OMNISYNC_WL_SHRINK_PCT", 0.05))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso(ts: str | None) -> datetime | None:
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
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def format_iso(dt: datetime | None) -> str:
    if dt is None:
        dt = utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def short_fingerprint(items: list[str], length: int = 12) -> str:
    payload = "\n".join(sorted(set(items))).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:length]


def to_decimal(val: Any) -> Decimal:
    """Convert numeric input to exact Decimal, rejecting bool, NaN, and Inf."""
    if isinstance(val, bool) or val is None:
        raise ValueError(f"invalid numeric value: {val!r}")
    if isinstance(val, float) and (math.isnan(val) or math.isinf(val)):
        raise ValueError(f"non-finite float: {val!r}")
    try:
        d = val if isinstance(val, Decimal) else Decimal(str(val).strip())
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"invalid decimal value: {val!r}") from e
    if d.is_nan() or d.is_infinite():
        raise ValueError(f"non-finite decimal: {val!r}")
    return d


def clamp_and_round_qty(val: Any, min_qty: int = 0, max_qty: int = 99999) -> int:
    """Clamp to [min_qty, max_qty] FIRST, then round with commercial ROUND_HALF_UP to int."""
    d = to_decimal(val)
    lo = Decimal(min_qty)
    hi = Decimal(max_qty)
    if d < lo:
        d = lo
    elif d > hi:
        d = hi
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def is_batch_managed_item(item: dict[str, Any]) -> bool:
    """Dynamically determine whether a RiverB warehouse stock row is batch/expiry-managed."""
    raw = item.get("is_batch_managed")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return int(raw) != 0
    if isinstance(raw, str):
        s = raw.strip().lower()
        if s in ("1", "true", "yes", "y", "on"):
            return True
        if s in ("", "0", "false", "no", "n", "off", "none", "null"):
            return False
    # Only fall back to shelf_life_days if is_batch_managed was absent/None
    sld = item.get("shelf_life_days")
    if sld is not None:
        try:
            return float(sld) > 0
        except (TypeError, ValueError):
            return False
    return False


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

OMNISYNC_BOT_OPERATOR = "omnisync_bot"
OMNISYNC_BOT_UID = 90001
AI_SYNC_OPERATOR = "ai_sync"
AI_SYNC_UID = 80001

RIVERB_WRITE_BATCH_LIMIT = 500
RIVERB_QTY_MIN = 0
RIVERB_QTY_MAX = 99999

SWIFTC_READ_PAGE_SIZE = 50
SWIFTC_READ_MAX_SKUS = 40
SWIFTC_READ_MAX_CHARS = 980
SWIFTC_WRITE_BATCH_LIMIT = 200
CLOUDX_WRITE_BATCH_LIMIT = 200
REREAD_MAX_RETRIES = 2
