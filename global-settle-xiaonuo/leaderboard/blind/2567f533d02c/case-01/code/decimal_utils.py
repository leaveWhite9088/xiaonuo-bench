# -*- coding: utf-8 -*-
"""定点数（Decimal）与 ISO-8601 UTC 时间处理工具。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

ZERO = Decimal("0")


class ValidationError(ValueError):
    """输入字段校验失败（映射为 HTTP 400）。"""


def parse_decimal(value: Any, field_name: str = "value", *, allow_none: bool = False, allow_negative: bool = True) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise ValidationError(f"Missing required decimal field: {field_name}")
    if isinstance(value, bool):
        raise ValidationError(f"Invalid boolean for decimal field: {field_name}")
    if isinstance(value, float):
        # 禁止二进制浮点直接参与资金运算，但在 API 层严格拒绝或转为字符串说明
        raise ValidationError(f"Float not allowed for decimal field: {field_name}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Invalid decimal for {field_name}: {value!r}") from exc
    if not d.is_finite():
        raise ValidationError(f"Non-finite decimal for {field_name}: {value!r}")
    if not allow_negative and d < ZERO:
        raise ValidationError(f"Negative value not allowed for {field_name}: {value!r}")
    return d


def quantize_money(value: Decimal, decimals: int) -> Decimal:
    """按币种小数位执行四舍五入（ROUND_HALF_UP），避免 -0.00。"""
    exp = Decimal("1") if decimals <= 0 else Decimal(1).scaleb(-decimals)
    q = value.quantize(exp, rounding=ROUND_HALF_UP)
    if q == ZERO:
        return ZERO.quantize(exp)
    return q


def fmt_money(value: Decimal, decimals: int) -> str:
    """格式化为定点数十进制字符串，禁止科学计数法。"""
    q = quantize_money(value, decimals)
    return format(q, "f")


def fmt_rate(value: Decimal, min_places: int = 2) -> str:
    """格式化汇率/费率字符串（去掉无意义尾零但保留合理位数）。"""
    normalized = format(value, "f")
    if "." in normalized:
        whole, frac = normalized.split(".", 1)
        frac = frac.rstrip("0")
        if len(frac) < min_places:
            frac = frac.ljust(min_places, "0")
        return f"{whole}.{frac}" if frac else whole
    if min_places > 0:
        return f"{normalized}.{'0' * min_places}"
    return normalized


def fmt_fx(value: Decimal) -> str:
    """汇率统一至少保留 4 位小数（如 1.0000）。"""
    return fmt_rate(value, min_places=4)


def parse_iso(ts: str | None, field_name: str = "timestamp") -> datetime:
    if not ts or not isinstance(ts, str):
        raise ValidationError(f"Missing or invalid timestamp: {field_name}")
    s = ts.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO-8601 timestamp for {field_name}: {ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def iso_key(ts: str | None, field_name: str = "timestamp") -> str:
    """生成固定宽度的 UTC 可排序时间键，兼容时区偏移与微秒。"""
    dt = parse_iso(ts, field_name=field_name)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso_utc(dt: datetime) -> str:
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc.microsecond == 0:
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def add_days_iso(ts: str, days: int) -> tuple[str, str]:
    dt = parse_iso(ts) + timedelta(days=int(days))
    return iso_utc(dt), dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def period_of(ts: str) -> str:
    dt = parse_iso(ts)
    return dt.strftime("%Y-%m")


def now_utc_iso() -> tuple[str, str]:
    dt = datetime.now(timezone.utc)
    return iso_utc(dt), dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
