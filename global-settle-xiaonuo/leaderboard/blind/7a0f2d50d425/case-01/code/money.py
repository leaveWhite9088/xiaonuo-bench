# -*- coding: utf-8 -*-
"""定点数、时间与通用异常工具：全工程唯一的金额/时间规范化入口（严禁浮点算钱）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json


class ApiError(Exception):
    """业务层统一异常：由门面转换为 (status, body)。"""

    def __init__(self, status: int, error: str, detail: str = "") -> None:
        super().__init__(f"{error}: {detail}")
        self.status = status
        self.error = error
        self.detail = detail

    def body(self) -> dict:
        out = {"ok": False, "error": self.error}
        if self.detail:
            out["detail"] = self.detail
        return out


ZERO = Decimal("0")
ONE = Decimal("1")


def dec(value, field: str = "value", allow_none: bool = False, non_negative: bool = True) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise ApiError(400, "INVALID_AMOUNT", f"{field} 缺失")
    if isinstance(value, bool):
        raise ApiError(400, "INVALID_AMOUNT", f"{field} 非法")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ApiError(400, "INVALID_AMOUNT", f"{field} 不是合法十进制数")
    if not d.is_finite():
        raise ApiError(400, "INVALID_AMOUNT", f"{field} 非有限数")
    if non_negative and d < 0:
        raise ApiError(400, "INVALID_AMOUNT", f"{field} 不允许为负")
    return d


def quant(x: Decimal, decimals: int) -> Decimal:
    return x.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_HALF_UP)


def fmt(x: Decimal, decimals: int) -> str:
    return format(quant(x, decimals), "f")


def fmt_rate(x: Decimal, places: int = 4) -> str:
    return format(x.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP), "f")


def parse_ts(value, field: str = "timestamp", allow_none: bool = False) -> str | None:
    """解析 ISO8601 并规范化为 UTC 的 YYYY-MM-DDTHH:MM:SSZ（字典序即时间序）。"""
    if value is None or value == "":
        if allow_none:
            return None
        raise ApiError(400, "INVALID_TIMESTAMP", f"{field} 缺失")
    s = str(value).strip()
    try:
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        d = datetime.fromisoformat(s)
    except ValueError:
        raise ApiError(400, "INVALID_TIMESTAMP", f"{field} 不是合法 ISO 时间")
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    d = d.astimezone(timezone.utc).replace(microsecond=0)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def ts_to_dt(ts: str) -> datetime:
    return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def add_days(ts: str, days: int) -> str:
    return (ts_to_dt(ts) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def period_of(ts: str) -> str:
    return ts[:7]


def jdump(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def jload(s: str | None, default=None):
    if s is None or s == "":
        return default
    return json.loads(s)


def require_str(payload: dict, key: str) -> str:
    v = payload.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ApiError(400, "INVALID_REQUEST", f"{key} 缺失或非法")
    return v.strip()
