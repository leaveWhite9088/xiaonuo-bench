# -*- coding: utf-8 -*-
"""定点十进制金额与时间解析工具。

全局唯一货币计算入口：严禁 float 参与任何分账运算；
所有金额进出统一经 parse_money / q（按国家 currency_decimals 取位，ROUND_HALF_UP）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


class MoneyError(ValueError):
    """非法金额、比例或时间戳格式（对外映射 400 INVALID_AMOUNT）。"""


def parse_money(value, field: str = "amount") -> Decimal:
    """把契约里的定点数字符串（或 int）解析为 Decimal；拒绝缺失/非有限值。"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool) or value is None:
        raise MoneyError(f"非法金额字段 {field}: {value!r}")
    if isinstance(value, float):
        # JSON 数字亦按其字面十进制处理，避免二进制浮点残留
        value = repr(value)
    if not isinstance(value, (str, int)):
        raise MoneyError(f"非法金额字段 {field}: {value!r}")
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise MoneyError(f"非法金额字段 {field}: {value!r}") from None
    if not d.is_finite():
        raise MoneyError(f"非法金额字段 {field}: {value!r}")
    return d


def qd(value: Decimal, decimals: int) -> Decimal:
    """按货币小数位取位（财务惯例四舍五入 HALF_UP）。"""
    exp = Decimal(1).scaleb(-int(decimals))
    return value.quantize(exp, rounding=ROUND_HALF_UP)


def q(value: Decimal, decimals: int) -> str:
    """取位并输出定点数字符串（严禁科学计数法）。"""
    return str(qd(value, decimals))


def parse_iso(ts: str | None) -> datetime | None:
    """解析 ISO8601（兼容 Z 后缀与 naive 时间，naive 一律视为 UTC）。"""
    if ts is None or (isinstance(ts, str) and not ts.strip()):
        return None
    t = str(ts).strip()
    if t.endswith(("Z", "z")):
        t = t[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(t)
    except ValueError:
        raise MoneyError(f"非法时间戳: {ts!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def period_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m")


def allocate_proportional(total: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """把 total 按权重比例切分到各桶（逐桶取位，尾差补给最后一个非零桶，确保合计=total）。"""
    n = len(weights)
    if n == 0:
        return []
    wsum = sum(weights)
    if wsum == 0:
        share = qd(total / Decimal(n), decimals)
        parts = [share] * n
        parts[-1] = qd(total - sum(parts[:-1]), decimals)
        return parts
    parts = [qd(total * w / wsum, decimals) for w in weights]
    drift = qd(total - sum(parts), decimals)
    for i in range(n - 1, -1, -1):
        if weights[i] != 0:
            parts[i] = qd(parts[i] + drift, decimals)
            break
    return parts
