# -*- coding: utf-8 -*-
"""十进制定点数运算与双时间线（ISO-8601 UTC）工具函数。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from errors import ApiError

ISO_DEFAULT_DECIMALS: dict[str, int] = {
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "CLP": 0,
    "ISK": 0,
    "BHD": 3,
    "KWD": 3,
    "OMR": 3,
    "JOD": 3,
    "TND": 3,
}


def parse_decimal(val: Any, field_name: str = "amount") -> Decimal:
    if val is None or isinstance(val, bool) or isinstance(val, float):
        if isinstance(val, float):
            # Convert via str if caller passed JSON number, though contract uses strings/ints
            val = str(val)
        else:
            raise ApiError(400, "INVALID_AMOUNT", f"非法数值字段: {field_name}")
    try:
        d = Decimal(str(val).strip())
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ApiError(400, "INVALID_AMOUNT", f"无法解析十进制数 {field_name}: {val}") from exc
    if not d.is_finite():
        raise ApiError(400, "INVALID_AMOUNT", f"非有限数值 {field_name}: {val}")
    return d


def parse_non_neg_decimal(val: Any, field_name: str = "amount") -> Decimal:
    d = parse_decimal(val, field_name)
    if d < Decimal("0"):
        raise ApiError(400, "INVALID_AMOUNT", f"字段不能为负数 {field_name}: {val}")
    return d


def parse_pos_decimal(val: Any, field_name: str = "amount") -> Decimal:
    d = parse_decimal(val, field_name)
    if d <= Decimal("0"):
        raise ApiError(400, "INVALID_AMOUNT", f"字段必须大于零 {field_name}: {val}")
    return d


def quantum_for_decimals(decimals: int) -> Decimal:
    if decimals <= 0:
        return Decimal("1")
    return Decimal("1").scaleb(-decimals)


def quantize_amount(val: Decimal, decimals: int, rounding=ROUND_HALF_UP) -> Decimal:
    q = quantum_for_decimals(decimals)
    res = val.quantize(q, rounding=rounding)
    if res == Decimal("0"):
        res = Decimal("0").quantize(q)
    return res


def fmt_amount(val: Decimal | str | int, decimals: int) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    q = quantize_amount(d, decimals)
    return f"{q:.{max(0, decimals)}f}"


def fmt_rate(val: Decimal | str, min_decimals: int = 4) -> str:
    d = val if isinstance(val, Decimal) else Decimal(str(val))
    q_min = quantum_for_decimals(min_decimals)
    if d == d.quantize(q_min):
        return f"{d.quantize(q_min):.{min_decimals}f}"
    s = format(d.normalize(), "f")
    if "." not in s:
        return f"{s}.{'0' * min_decimals}"
    int_part, frac_part = s.split(".", 1)
    if len(frac_part) < min_decimals:
        frac_part = frac_part.ljust(min_decimals, "0")
    return f"{int_part}.{frac_part}"


def parse_iso_dt(ts: str | None, field_name: str = "timestamp") -> datetime:
    if not ts or not isinstance(ts, str):
        raise ApiError(400, "INVALID_TIMESTAMP", f"缺少或非法时间戳: {field_name}")
    raw = ts.strip()
    if raw.endswith("Z") or raw.endswith("z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ApiError(400, "INVALID_TIMESTAMP", f"时间戳格式错误 {field_name}: {ts}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def normalize_iso(ts: str | None, field_name: str = "timestamp") -> str:
    dt = parse_iso_dt(ts, field_name)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_epoch_ms(ts: str | None, field_name: str = "timestamp") -> int:
    dt = parse_iso_dt(ts, field_name)
    return int(round(dt.timestamp() * 1000))


def add_days_iso(ts: str, days: int) -> str:
    dt = parse_iso_dt(ts) + timedelta(days=int(days))
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def period_from_iso(ts: str) -> str:
    dt = parse_iso_dt(ts)
    return dt.strftime("%Y-%m")


def year_from_iso(ts: str) -> str:
    dt = parse_iso_dt(ts)
    return dt.strftime("%Y")


def validate_date_ymd(d: Any, field_name: str = "date") -> str:
    if not d or not isinstance(d, str):
        raise ApiError(400, "INVALID_DATE", f"缺少或非法日期字段: {field_name}")
    s = d.strip()
    try:
        dt = datetime.strptime(s, "%Y-%m-%d")
    except ValueError as exc:
        raise ApiError(400, "INVALID_DATE", f"日期格式须为 YYYY-MM-DD ({field_name}): {d}") from exc
    return dt.strftime("%Y-%m-%d")


def validate_period_ym(p: Any, field_name: str = "period") -> str:
    if not p or not isinstance(p, str):
        raise ApiError(400, "INVALID_PERIOD", f"缺少或非法会计期间字段: {field_name}")
    s = p.strip()
    if len(s) != 7 or s[4] != "-":
        raise ApiError(400, "INVALID_PERIOD", f"会计期间格式须为 YYYY-MM ({field_name}): {p}")
    try:
        yr = int(s[:4])
        mo = int(s[5:7])
    except ValueError as exc:
        raise ApiError(400, "INVALID_PERIOD", f"会计期间数值非法 ({field_name}): {p}") from exc
    if yr < 1970 or yr > 9999 or mo < 1 or mo > 12:
        raise ApiError(400, "INVALID_PERIOD", f"会计期间超出合法范围 ({field_name}): {p}")
    return f"{yr:04d}-{mo:02d}"


def next_period_ym(period: str) -> str:
    yr = int(period[:4])
    mo = int(period[5:7])
    if mo == 12:
        return f"{yr + 1:04d}-01"
    return f"{yr:04d}-{mo + 1:02d}"


def allocate_proportional(
    total_target: Decimal,
    weights: list[Decimal],
    decimals: int,
) -> list[Decimal]:
    """按权重比例分配目标金额，保证分摊结果之和严格等于 total_target（最大余数/末项兜底无尾差）。"""
    n = len(weights)
    if n == 0:
        return []
    q = quantum_for_decimals(decimals)
    zero = Decimal("0").quantize(q)
    total_target = quantize_amount(total_target, decimals)
    if total_target == zero:
        return [zero for _ in range(n)]

    weight_sum = sum(weights, Decimal("0"))
    if weight_sum <= Decimal("0"):
        base = quantize_amount(total_target / Decimal(n), decimals)
        out = [base for _ in range(n)]
        out[-1] = quantize_amount(total_target - sum(out[:-1], Decimal("0")), decimals)
        return out

    sign = Decimal("-1") if total_target < Decimal("0") else Decimal("1")
    abs_target = abs(total_target)
    scaled_units = int(round(abs_target / q))

    exact_shares = [(w / weight_sum) * Decimal(scaled_units) for w in weights]
    floors = [int(s // Decimal("1")) for s in exact_shares]
    remainders = [(exact_shares[i] - Decimal(floors[i]), weights[i], -i) for i in range(n)]
    shortfall = scaled_units - sum(floors)
    for _, _, neg_idx in sorted(remainders, reverse=True)[: max(0, shortfall)]:
        floors[-neg_idx] += 1

    return [quantize_amount(sign * Decimal(u) * q, decimals) for u in floors]
