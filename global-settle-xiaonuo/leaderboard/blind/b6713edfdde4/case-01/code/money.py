# -*- coding: utf-8 -*-
"""定点数金额运算与 ISO-8601 UTC 时间处理工具模块。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

ZERO = Decimal("0")
ONE = Decimal("1")


class ValidationError(ValueError):
    """输入字段校验失败（映射为 HTTP 400）。"""


class ConflictError(RuntimeError):
    """业务状态冲突（映射为 HTTP 409）。"""


class ForbiddenError(PermissionError):
    """越权访问（映射为 HTTP 403）。"""


class NotFoundError(LookupError):
    """目标资源不存在（映射为 HTTP 404）。"""


def to_decimal(value: object, field: str = "amount") -> Decimal:
    """严格将输入转换为 Decimal，拒绝浮点数精度污染、NaN 与 Infinity。"""
    if value is None:
        raise ValidationError(f"Missing required decimal field: {field}")
    if isinstance(value, bool):
        raise ValidationError(f"Invalid boolean for decimal field: {field}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Invalid decimal value for {field}: {value!r}") from exc
    if not d.is_finite():
        raise ValidationError(f"Non-finite decimal value for {field}: {value!r}")
    return d


def to_optional_decimal(value: object, field: str = "amount", default: Decimal = ZERO) -> Decimal:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    return to_decimal(value, field)


def quantize_amount(value: Decimal, decimals: int) -> Decimal:
    """按指定币种小数位执行银行家外常规四舍五入（ROUND_HALF_UP）。"""
    exp = ONE if decimals <= 0 else ONE.scaleb(-decimals)
    q = value.quantize(exp, rounding=ROUND_HALF_UP)
    if q == ZERO:
        return ZERO.quantize(exp)
    return q


def fmt_amount(value: Decimal, decimals: int) -> str:
    """格式化为固定小数位的十进制字符串，禁止科学计数法与 -0.00。"""
    q = quantize_amount(value, decimals)
    if decimals <= 0:
        return f"{q:.0f}"
    return f"{q:.{decimals}f}"


def fmt_rate(value: Decimal, decimals: int = 4) -> str:
    q = quantize_amount(value, decimals)
    return f"{q:.{decimals}f}"


def parse_iso(ts: str) -> datetime:
    """解析 ISO-8601 时间字符串并统一归一化为 UTC aware datetime。"""
    if not ts or not isinstance(ts, str):
        raise ValidationError(f"Invalid ISO timestamp: {ts!r}")
    raw = ts.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO timestamp: {ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_sortable_ts(ts: str) -> str:
    """转为等宽 UTC ISO 字符串（含微秒），用于 SQLite 精确字典序比较。"""
    dt = parse_iso(ts)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def to_display_ts(dt: datetime) -> str:
    utc = dt.astimezone(timezone.utc)
    if utc.microsecond:
        return utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days_sortable(ts: str, days: int) -> str:
    dt = parse_iso(ts) + timedelta(days=int(days))
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def extract_period(ts: str) -> str:
    """从 ISO 时间戳提取账期 YYYY-MM（UTC）。"""
    return parse_iso(ts).strftime("%Y-%m")
