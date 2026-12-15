# -*- coding: utf-8 -*-
"""Decimal 金额、时间与通用 HTTP 错误工具。

所有金融计算使用 decimal.Decimal（ROUND_HALF_UP 量化），绝不使用二进制浮点。
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re


class ApiError(Exception):
    """业务可预期错误，携带 HTTP 状态码与稳定错误码。"""

    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict:
        body = {"ok": False, "error": self.code}
        if self.detail:
            body["detail"] = self.detail
        return body


_ZERO_RE = re.compile(r"^-?0+(?:\.0+)?$")
_NUM_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")


def parse_decimal(value, field: str = "value", *, allow_negative: bool = False,
                  required: bool = True, default: str | None = None) -> Decimal | None:
    """解析十进制金额/比例字段，拒绝浮点、NaN、Infinity 与科学计数法。"""
    if value is None or (isinstance(value, str) and value.strip() == ""):
        if default is not None:
            value = default
        elif required:
            raise ApiError(400, "INVALID_AMOUNT", f"{field} is required")
        else:
            return None
    if isinstance(value, bool):
        raise ApiError(400, "INVALID_AMOUNT", f"{field} must be decimal string")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not _NUM_RE.match(s):
            raise ApiError(400, "INVALID_AMOUNT", f"{field} is not a valid decimal string")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ApiError(400, "INVALID_AMOUNT", f"{field} is not a valid decimal") from exc
    else:
        # 拒绝 float 直接入账，避免二进制误差
        raise ApiError(400, "INVALID_AMOUNT", f"{field} must be decimal string")
    if not d.is_finite():
        raise ApiError(400, "INVALID_AMOUNT", f"{field} must be finite")
    if not allow_negative and d < 0:
        raise ApiError(400, "INVALID_AMOUNT", f"{field} must not be negative")
    return d


def parse_qty(value, field: str = "qty") -> int:
    if isinstance(value, bool):
        raise ApiError(400, "INVALID_QTY", f"{field} must be integer")
    if isinstance(value, int):
        q = value
    elif isinstance(value, str) and re.match(r"^\d+$", value.strip()):
        q = int(value.strip())
    else:
        raise ApiError(400, "INVALID_QTY", f"{field} must be positive integer")
    if q <= 0:
        raise ApiError(400, "INVALID_QTY", f"{field} must be positive")
    return q


def quantize(value: Decimal, decimals: int) -> Decimal:
    """按货币小数位四舍五入（商业财务 ROUND_HALF_UP）。"""
    if decimals <= 0:
        q = Decimal(1)
    else:
        q = Decimal(1).scaleb(-decimals)
    out = value.quantize(q, rounding=ROUND_HALF_UP)
    if out == 0:
        out = abs(out)  # 消除 -0.00
    return out


def fmt_money(value: Decimal, decimals: int) -> str:
    q = quantize(value, decimals)
    if q == 0:
        q = abs(q)
    if decimals <= 0:
        return str(int(q))
    return f"{q:.{decimals}f}"


def parse_dec_or_none(value, field: str, allow_negative: bool = False) -> Decimal | None:
    if value is None:
        return None
    return parse_decimal(value, field, allow_negative=allow_negative, required=False)


def parse_ts(value) -> datetime | None:
    """解析 ISO8601 时间（支持 Z / 偏移 / 无时区按 UTC）。"""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ApiError(400, "INVALID_TIMESTAMP", f"invalid timestamp: {value}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_to_str(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def period_of(ts: str | None) -> str:
    if not ts:
        return ""
    s = str(ts).strip()
    if len(s) >= 7 and s[4] == "-" and s[7:8] in ("-", ""):
        return s[:7]
    dt = parse_ts(ts)
    return dt.strftime("%Y-%m") if dt else ""
