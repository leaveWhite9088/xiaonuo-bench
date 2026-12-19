# -*- coding: utf-8 -*-
"""配置参数、常量与 UTC 时间工具（支持 X-Mock-Now 虚拟时钟）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import os
from typing import Any

PLATFORMS: tuple[str, ...] = ("cloudx", "riverb", "swiftc")

STAGE1_JOBS: tuple[str, ...] = (
    "mapping_rebuild",
    "combo_refresh",
    "poll_capture",
    "broadcaster",
    "full_calibration",
)

ALL_JOBS: tuple[str, ...] = STAGE1_JOBS + ("whitelist_daily",)

# 云象方向字典（moving_cnt 始终按绝对值取幅值，严格由 operate_type 决定正负）
CLOUDX_DEC_TYPES: frozenset[str] = frozenset({"SALE_OUT", "MANUAL_SUB", "EXCHANGE_OUT"})
CLOUDX_INC_TYPES: frozenset[str] = frozenset({"SALE_REFUND", "MANUAL_ADD", "PURCHASE_IN"})
CLOUDX_VALID_TYPES: frozenset[str] = CLOUDX_DEC_TYPES | CLOUDX_INC_TYPES
CLOUDX_SALE_TYPES: frozenset[str] = frozenset({"SALE_OUT", "SALE_REFUND"})

# 百川合法业务类型
RIVERB_VALID_TYPES: frozenset[str] = frozenset({"ORDER_SALE", "ORDER_REFUND", "MANUAL_ADJUST"})
RIVERB_SALE_TYPES: frozenset[str] = frozenset({"ORDER_SALE", "ORDER_REFUND"})

# 捷通合法 flow_type
SWIFTC_VALID_TYPES: frozenset[int] = frozenset({1, 2, 101, 151, 203, 253})
SWIFTC_SALE_TYPES: frozenset[int] = frozenset({1, 2})
SWIFTC_ECHO_TYPES: frozenset[int] = frozenset({151, 203, 253})

# 回声与人工同步标记
BOT_OPERATOR = "omnisync_bot"
BOT_UID = 90001
ECHO_PREFIX = "OMNISYNC:"
MANUAL_SYNC_OPERATOR = "ai_sync"
MANUAL_SYNC_UID = 80001
MANUAL_SYNC_REMARK = "需要同步"

RIVERB_MAX_BATCH = 500
SWIFTC_READ_PAGE_SIZE = 50
SWIFTC_MAX_CHUNK_SKUS = 40
SWIFTC_MAX_CHUNK_CHARS = 1000

ALREADY_EXISTS_KEYS: tuple[str, ...] = (
    "商品编码已全部存在",
    "sku 已存在",
    "sku已存在",
    "已存在，无需重复创建",
    "already exists",
)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    """运行期环境变量参数（每次调用时动态读取以便测试覆写）。"""

    poll_max_flows: int
    safety_lag_sec: int
    swiftc_lookback_sec: int
    mapping_removal_threshold: int
    wl_daily_add_cap: int
    wl_shrink_pct: float
    swiftc_chunk_sec: int = 1800
    cloudx_lookback_sec: int = 120
    riverb_lookback_sec: int = 120

    @classmethod
    def from_env(cls) -> "Settings":
        lag = max(0, _env_int("OMNISYNC_SAFETY_LAG_SEC", 120))
        return cls(
            poll_max_flows=max(1, _env_int("OMNISYNC_POLL_MAX_FLOWS", 200)),
            safety_lag_sec=lag,
            swiftc_lookback_sec=max(0, _env_int("OMNISYNC_SWIFTC_LOOKBACK_SEC", 1800)),
            mapping_removal_threshold=max(0, _env_int("OMNISYNC_MAPPING_REMOVAL_THRESHOLD", 20)),
            wl_daily_add_cap=max(0, _env_int("OMNISYNC_WL_DAILY_ADD_CAP", 30)),
            wl_shrink_pct=max(0.0, _env_float("OMNISYNC_WL_SHRINK_PCT", 0.05)),
            swiftc_chunk_sec=max(60, _env_int("OMNISYNC_SWIFTC_CHUNK_SEC", 1800)),
            cloudx_lookback_sec=max(lag, 120),
            riverb_lookback_sec=max(lag, 120),
        )


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_ts(raw: str | None) -> datetime | None:
    """解析 ISO-8601 UTC 或 'YYYY-MM-DD HH:MM:SS' 时间字符串为 tz-aware UTC datetime。"""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    if " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def fmt_ts(dt: datetime) -> str:
    """统一格式化为 ISO-8601 UTC 秒级字符串 YYYY-MM-DDTHH:MM:SSZ。"""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_date(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%d")


def resolve_now(mock_now_header: str | None = None) -> datetime:
    dt = parse_ts(mock_now_header)
    return dt if dt is not None else utc_now()


def shift_sec(dt: datetime, seconds: int) -> datetime:
    return dt + timedelta(seconds=seconds)


def to_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def is_batch_flag(value: Any) -> bool:
    """动态判定百川批次/效期管理标记（支持 bool / int / '1' / 'true' / 'yes' / '是'）。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return int(value) == 1
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "是")
    return False


def parse_decimal(value: Any) -> Decimal:
    """严格解析有限十进制数（拒绝 bool / None / NaN / Inf）。"""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"invalid numeric value: {value!r}")
    if isinstance(value, Decimal):
        dec = value
    else:
        try:
            dec = Decimal(str(value).strip())
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"invalid numeric value: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"non-finite numeric value: {value!r}")
    return dec


def clamp_and_round_qty(raw_value: Any, *, min_qty: int = 0, max_qty: int = 99999) -> int:
    """先将有限数值钳制至 [min_qty, max_qty]，再执行商业四舍五入（ROUND_HALF_UP）。"""
    val = parse_decimal(raw_value)
    clamped = min(max(val, Decimal(int(min_qty))), Decimal(int(max_qty)))
    rounded = clamped.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(rounded)


def is_already_exists_error(reason: str) -> bool:
    low = str(reason or "").strip().lower()
    return any(k in low for k in ALREADY_EXISTS_KEYS)
