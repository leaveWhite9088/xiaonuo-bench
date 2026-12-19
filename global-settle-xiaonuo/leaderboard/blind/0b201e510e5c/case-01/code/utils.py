# -*- coding: utf-8 -*-
"""定点数金额、汇率、时间工具函数与通用异常定义。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


class AppError(Exception):
    """业务层带 HTTP 状态码的结构化异常。"""
    def __init__(self, status: int, error: str, detail: str = "") -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def to_dec(val: Any, allow_none: bool = False, field: str = "amount") -> Decimal | None:
    if val is None:
        if allow_none:
            return None
        raise AppError(400, "INVALID_AMOUNT", f"Missing required numeric field: {field}")
    if isinstance(val, Decimal):
        return val
    if isinstance(val, float):
        raise AppError(400, "FLOAT_FORBIDDEN", f"Float value not allowed for {field}")
    if isinstance(val, int):
        return Decimal(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            if allow_none:
                return None
            raise AppError(400, "INVALID_AMOUNT", f"Empty numeric string for {field}")
        try:
            d = Decimal(s)
            if not d.is_finite():
                raise AppError(400, "INVALID_AMOUNT", f"Non-finite number for {field}")
            return d
        except InvalidOperation:
            raise AppError(400, "INVALID_AMOUNT", f"Invalid decimal string for {field}: {val}")
    raise AppError(400, "INVALID_AMOUNT", f"Unsupported type for {field}: {type(val).__name__}")


def quantize_dec(val: Decimal, decimals: int = 2) -> Decimal:
    if decimals <= 0:
        q = Decimal("1")
    else:
        q = Decimal("1." + ("0" * decimals))
    return val.quantize(q, rounding=ROUND_HALF_UP)


def fmt_dec(val: Decimal | str | int, decimals: int = 2) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    qd = quantize_dec(d, decimals)
    if decimals <= 0:
        return f"{int(qd)}"
    return f"{qd:.{decimals}f}"


def fmt_rate(val: Decimal | str | int, decimals: int = 4) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    qd = quantize_dec(d, decimals)
    return f"{qd:.{decimals}f}"


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise AppError(400, "INVALID_TIMESTAMP", f"Invalid ISO timestamp: {ts}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_iso(dt: datetime | str | None) -> str | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        parsed = parse_iso(dt)
        if parsed is None:
            return None
        dt = parsed
    dt_utc = dt.astimezone(timezone.utc)
    if dt_utc.microsecond:
        return dt_utc.isoformat().replace("+00:00", "Z")
    return dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return to_iso(datetime.now(timezone.utc)) or "2026-01-01T00:00:00Z"


def add_days_iso(ts: str, days: int) -> str:
    dt = parse_iso(ts)
    if dt is None:
        raise AppError(400, "INVALID_TIMESTAMP", f"Invalid timestamp: {ts}")
    return to_iso(dt + timedelta(days=days)) or ts


def period_of(ts: str) -> str:
    dt = parse_iso(ts)
    if dt is None:
        return "1970-01"
    return dt.strftime("%Y-%m")


def next_period(period: str) -> str:
    parts = (period or "1970-01").split("-")
    y = int(parts[0])
    m = int(parts[1])
    if m >= 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"

