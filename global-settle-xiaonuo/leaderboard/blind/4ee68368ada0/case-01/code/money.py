# -*- coding: utf-8 -*-
"""定点数与双时间线时间戳工具模块（严禁使用二进制 float 参与金额计算）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")

_ZERO_DEC_CURRENCIES = {"JPY", "KRW", "VND", "CLP", "ISK", "IDR"}


class ValidationError(ValueError):
    """输入字段或数值校验错误（映射为 HTTP 400）。"""


def to_dec(value: Any, field_name: str = "value", *, allow_none: bool = False, default: Decimal | None = None) -> Decimal:
    """将字符串/整数/Decimal 安全转换为 Decimal，拒绝 float 传入或非法文本。"""
    if value is None:
        if allow_none:
            return ZERO if default is None else default
        raise ValidationError(f"缺少必填数值字段: {field_name}")
    if isinstance(value, bool):
        raise ValidationError(f"非法数值字段 {field_name}: {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            if allow_none:
                return ZERO if default is None else default
            raise ValidationError(f"空数值字段: {field_name}")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValidationError(f"非法十进制字符串 {field_name}: {value!r}") from e
    elif isinstance(value, float):
        # 尽量兼容外部 JSON 意外传 number 的情况，经 str() 转换避免二进制尾数
        try:
            d = Decimal(str(value))
        except InvalidOperation as e:
            raise ValidationError(f"非法数值字段 {field_name}: {value!r}") from e
    else:
        raise ValidationError(f"非法数值类型 {field_name}: {type(value).__name__}")

    if not d.is_finite():
        raise ValidationError(f"数值必须有限: {field_name}={value!r}")
    return d


def quantize(value: Decimal, decimals: int) -> Decimal:
    """按货币小数位 ROUND_HALF_UP 舍入并消除 -0.00。"""
    exp = Decimal("1") if decimals <= 0 else Decimal("1").scaleb(-decimals)
    q = value.quantize(exp, rounding=ROUND_HALF_UP)
    if q == ZERO:
        return ZERO.quantize(exp)
    return q


def fmt(value: Decimal | str | int | None, decimals: int) -> str:
    """格式化为不带科学计数法的定点数字符串。"""
    d = ZERO if value is None else to_dec(value, allow_none=True)
    q = quantize(d, decimals)
    return format(q, "f")


def fmt_rate(value: Decimal | str | None, min_decimals: int = 0) -> str:
    """格式化税率/汇率字符串，避免科学计数法。"""
    d = ZERO if value is None else to_dec(value, allow_none=True)
    if min_decimals > 0:
        exp = Decimal("1").scaleb(-min_decimals)
        # 若原始精度更高则保留，否则至少补齐到 min_decimals
        if -d.as_tuple().exponent < min_decimals:
            d = d.quantize(exp)
    return format(d, "f")


def default_currency_decimals(currency: str) -> int:
    return 0 if (currency or "").upper() in _ZERO_DEC_CURRENCIES else 2


def parse_iso(ts: str | None) -> datetime | None:
    """解析 ISO-8601 时间戳为 UTC timezone-aware datetime。"""
    if ts is None:
        return None
    s = str(ts).strip()
    if not s:
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as e:
        raise ValidationError(f"非法 ISO 时间戳: {ts!r}") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def norm_iso(ts: str | None) -> str | None:
    """归一化为固定宽度 UTC 字符串，确保 SQLite 字典序比较与时间序严格等价。"""
    dt = parse_iso(ts)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def raw_iso(ts: str | None, fallback: str | None = None) -> str | None:
    if ts is None or not str(ts).strip():
        return fallback
    return str(ts).strip()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days_norm(norm_ts: str, days: int) -> str:
    dt = parse_iso(norm_ts)
    assert dt is not None
    return (dt + timedelta(days=int(days))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def period_of(norm_or_raw_ts: str) -> str:
    dt = parse_iso(norm_or_raw_ts)
    assert dt is not None
    return dt.strftime("%Y-%m")


def year_of(norm_or_raw_ts: str) -> str:
    dt = parse_iso(norm_or_raw_ts)
    assert dt is not None
    return dt.strftime("%Y")


def parse_period_bounds(period: str) -> tuple[str, str]:
    """返回 YYYY-MM 账期的 [start_norm, end_exclusive_norm)。"""
    parts = period.strip().split("-")
    if len(parts) != 2:
        raise ValidationError(f"非法账期格式: {period!r}")
    y, m = int(parts[0]), int(parts[1])
    if m < 1 or m > 12:
        raise ValidationError(f"非法月份: {period!r}")
    start = datetime(y, m, 1, tzinfo=timezone.utc)
    if m == 12:
        end = datetime(y + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(y, m + 1, 1, tzinfo=timezone.utc)
    return start.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), end.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
