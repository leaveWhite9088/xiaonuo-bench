# -*- coding: utf-8 -*-
"""定点数金融运算与双时间线 UTC 时间规范化工具模块（严禁浮点数）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

ZERO = Decimal("0")
ONE = Decimal("1")

_ZERO_DECIMAL_CURRENCIES = frozenset({"JPY", "KRW", "VND", "IDR", "CLP", "TWD"})


class ValidationError(ValueError):
    """输入数据格式或业务校验失败（对应 HTTP 400）。"""


class ConflictError(RuntimeError):
    """业务状态冲突（对应 HTTP 409）。"""


class ForbiddenError(PermissionError):
    """权限隔离越权访问（对应 HTTP 403）。"""


class NotFoundError(LookupError):
    """目标实体或资源不存在（对应 HTTP 404）。"""


def to_decimal(value: object, field_name: str = "amount") -> Decimal:
    """将字符串/整数/Decimal 严格解析为 Decimal，拒绝布尔值、NaN、Infinity 与浮点误差风险。"""
    if value is None or isinstance(value, bool):
        raise ValidationError(f"Invalid decimal for {field_name}: {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValidationError(f"Empty decimal for {field_name}")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValidationError(f"Invalid decimal for {field_name}: {value!r}") from exc
    elif isinstance(value, float):
        # 仅作输入兼容，立即经 str 转为 Decimal，绝不参与浮点运算
        try:
            d = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValidationError(f"Invalid decimal for {field_name}: {value!r}") from exc
    else:
        raise ValidationError(f"Unsupported type for {field_name}: {type(value).__name__}")
    if not d.is_finite():
        raise ValidationError(f"Non-finite decimal for {field_name}: {value!r}")
    return ZERO if d == 0 else d


def to_non_negative_decimal(value: object, field_name: str = "amount") -> Decimal:
    d = to_decimal(value, field_name)
    if d < ZERO:
        raise ValidationError(f"Negative value not allowed for {field_name}: {d}")
    return d


def to_positive_decimal(value: object, field_name: str = "amount") -> Decimal:
    d = to_decimal(value, field_name)
    if d <= ZERO:
        raise ValidationError(f"Positive value required for {field_name}: {d}")
    return d


def quantize_money(amount: Decimal, decimals: int) -> Decimal:
    """按货币小数位 ROUND_HALF_UP 四舍五入并归一化 -0。"""
    if decimals < 0:
        raise ValidationError(f"Invalid currency decimals: {decimals}")
    q = Decimal("1") if decimals == 0 else Decimal("1").scaleb(-decimals)
    res = amount.quantize(q, rounding=ROUND_HALF_UP)
    return ZERO.quantize(q) if res == 0 else res


def fmt_money(amount: Decimal, decimals: int) -> str:
    """输出定点十进制字符串（杜绝科学计数法与 -0.00）。"""
    q = quantize_money(amount, decimals)
    return format(q, "f")


def fmt_rate(rate: Decimal, min_decimals: int = 4) -> str:
    """格式化汇率/费率字符串，避免科学计数法。"""
    if rate == 0:
        rate = ZERO
    s = format(rate.normalize(), "f")
    if "." in s:
        int_part, frac_part = s.split(".", 1)
        if len(frac_part) < min_decimals:
            frac_part = frac_part.ljust(min_decimals, "0")
        return f"{int_part}.{frac_part}"
    if min_decimals > 0:
        return f"{s}.{'0' * min_decimals}"
    return s


def default_currency_decimals(currency: str) -> int:
    return 0 if (currency or "").upper() in _ZERO_DECIMAL_CURRENCIES else 2


def parse_iso(ts: str, field_name: str = "timestamp") -> datetime:
    """解析 ISO-8601 时间字符串并统一换算至 UTC datetime。"""
    if not isinstance(ts, str) or not ts.strip():
        raise ValidationError(f"Missing or invalid timestamp for {field_name}")
    raw = ts.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValidationError(f"Invalid ISO timestamp for {field_name}: {ts!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def canonical_ts(ts: str, field_name: str = "timestamp") -> str:
    """将任意合法 ISO 时间统一规整为按字典序可比的 UTC 字符串 YYYY-MM-DDTHH:MM:SS.ffffffZ。"""
    dt = parse_iso(ts, field_name)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def format_iso_z(dt: datetime) -> str:
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc.microsecond == 0:
        return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def add_days_canonical(ts: str, days: int) -> str:
    dt = parse_iso(ts) + timedelta(days=days)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def month_period(ts: str) -> str:
    dt = parse_iso(ts)
    return dt.strftime("%Y-%m")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
