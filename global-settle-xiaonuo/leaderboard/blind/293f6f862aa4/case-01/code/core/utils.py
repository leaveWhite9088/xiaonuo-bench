# -*- coding: utf-8 -*-
"""定点数金融运算、双时间线时间戳解析与业务异常工具。"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


class BizError(Exception):
    """受控业务异常，直接映射为网关 HTTP 状态码与标准错误响应体。"""

    def __init__(
        self,
        status: int,
        error: str,
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail
        self.extra = extra or {}

    def to_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"ok": False, "error": self.error}
        if self.detail:
            body["detail"] = self.detail
        body.update(self.extra)
        return body


ISO_DEFAULT_DECIMALS: dict[str, int] = {
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "CLP": 0,
    "ISK": 0,
    "BHD": 3,
    "KWD": 3,
    "OMR": 3,
}


def parse_iso_ts(raw: Any, field: str = "timestamp") -> int:
    """将 ISO-8601 字符串解析为 UTC 微秒级整数时间戳（严禁使用宿主机当前时钟）。"""
    if not isinstance(raw, str) or not raw.strip():
        raise BizError(400, "INVALID_TIMESTAMP", f"字段 {field} 必须是非空 ISO-8601 时间字符串")
    s = raw.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise BizError(400, "INVALID_TIMESTAMP", f"字段 {field} 格式非法: {raw}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = dt - epoch
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def add_days_ts(ts_us: int, days: int) -> int:
    return ts_us + int(days) * 86_400_000_000


def ts_to_period(raw_iso: str) -> str:
    """提取 UTC 口径下的归属账期 YYYY-MM。"""
    s = raw_iso.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return f"{dt.year:04d}-{dt.month:02d}"


def max_iso(iso_a: str, iso_b: str) -> tuple[str, int]:
    ts_a = parse_iso_ts(iso_a)
    ts_b = parse_iso_ts(iso_b)
    return (iso_a, ts_a) if ts_a >= ts_b else (iso_b, ts_b)


def to_dec(
    raw: Any,
    field: str = "amount",
    *,
    allow_neg: bool = False,
    allow_zero: bool = True,
) -> Decimal:
    """安全解析十进制金额/费率，拒绝 NaN/Inf、布尔值及非法负数。"""
    if raw is None or isinstance(raw, bool):
        raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 不能为空或布尔值")
    if isinstance(raw, Decimal):
        d = raw
    elif isinstance(raw, (int, str)):
        s = str(raw).strip()
        if not s:
            raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 不能为空字符串")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 非合法十进制数: {raw}") from exc
    elif isinstance(raw, float):
        try:
            d = Decimal(str(raw))
        except InvalidOperation as exc:
            raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 非法数值: {raw}") from exc
    else:
        raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 类型非法")

    if not d.is_finite():
        raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 不能为无穷或 NaN")
    if not allow_neg and d < Decimal("0"):
        raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 不能为负数: {d}")
    if not allow_zero and d == Decimal("0"):
        raise BizError(400, "INVALID_AMOUNT", f"字段 {field} 必须大于 0")
    if d == Decimal("0"):
        d = Decimal("0")
    return d


def quantize_money(val: Decimal, decimals: int) -> Decimal:
    q = Decimal(10) ** (-int(decimals)) if decimals > 0 else Decimal("1")
    res = val.quantize(q, rounding=ROUND_HALF_UP)
    if res == Decimal("0"):
        return Decimal("0").quantize(q)
    return res


def fmt_money(val: Decimal | str, decimals: int) -> str:
    d = Decimal(val) if not isinstance(val, Decimal) else val
    q = quantize_money(d, decimals)
    # format(q, 'f') 严格输出普通十进制字符串，绝不产生科学计数法
    return format(q, "f")


def fmt_fx(val: Decimal | str) -> str:
    d = Decimal(val) if not isinstance(val, Decimal) else val
    if d == Decimal("0"):
        return "0.0000"
    s = format(d, "f")
    if "." not in s:
        return f"{s}.0000"
    int_part, frac_part = s.split(".", 1)
    frac_trimmed = frac_part.rstrip("0")
    if len(frac_trimmed) <= 4:
        q = d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        return format(q, "f")
    return f"{int_part}.{frac_trimmed}"


def allocate_proportional(
    total: Decimal,
    weights: list[Decimal],
    decimals: int,
) -> list[Decimal]:
    """按权重比例切分总额并通过最大余数法兜底尾差，确保各分项之和严格等于 total。"""
    n = len(weights)
    if n == 0:
        return []
    total_q = quantize_money(total, decimals)
    w_sum = sum(weights, Decimal("0"))
    if w_sum == Decimal("0") or total_q == Decimal("0"):
        return [quantize_money(Decimal("0"), decimals) for _ in range(n)]

    unit = Decimal(10) ** (-int(decimals)) if decimals > 0 else Decimal("1")
    sign = Decimal("-1") if total_q < Decimal("0") else Decimal("1")
    abs_total = abs(total_q)

    exact_shares = [(abs_total * abs(w)) / abs(w_sum) for w in weights]
    floored = [
        (sh // unit) * unit if decimals == 0 else (int(sh / unit) * unit)
        for sh in exact_shares
    ]
    remainders = [exact_shares[i] - floored[i] for i in range(n)]
    diff_units = int(round((abs_total - sum(floored, Decimal("0"))) / unit))

    order = sorted(range(n), key=lambda idx: (remainders[idx], abs(weights[idx]), -idx), reverse=True)
    for k in range(max(0, diff_units)):
        floored[order[k % n]] += unit

    return [quantize_money(sign * v, decimals) for v in floored]
