# -*- coding: utf-8 -*-
"""定点数金额、比例、分配与 UTC 双时间线时间戳工具（全程严禁使用二进制 float）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import json
from typing import Any

ZERO = Decimal("0")
ONE = Decimal("1")
ONE_HUNDRED = Decimal("100")

DEFAULT_CURRENCY_DECIMALS = {
    "JPY": 0,
    "KRW": 0,
    "VND": 0,
    "EUR": 2,
    "USD": 2,
    "SGD": 2,
    "GBP": 2,
    "CNY": 2,
    "AUD": 2,
    "HKD": 2,
}

MAX_TS_US = 253402300799999999  # 9999-12-31T23:59:59.999999Z


class ValidationError(ValueError):
    """请求参数校验失败（对应 HTTP 400）。"""


def json_dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=_json_default)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return format(obj, "f")
    raise TypeError(f"无法序列化类型: {type(obj).__name__}")


def json_loads(raw: str | bytes) -> Any:
    """解析 JSON 时直接将数字字面量转为 Decimal，杜绝二进制 float 混入。"""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    return json.loads(raw, parse_float=Decimal)


def to_dec(value: Any, field: str = "value", *, allow_none: bool = False) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise ValidationError(f"字段 {field} 不能为空")
    if isinstance(value, bool):
        raise ValidationError(f"字段 {field} 不能为布尔值")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            if allow_none:
                return None
            raise ValidationError(f"字段 {field} 不能为空字符串")
        try:
            d = Decimal(s)
        except InvalidOperation as exc:
            raise ValidationError(f"字段 {field} 非法十进制数值: {value!r}") from exc
    elif isinstance(value, float):
        # 仅在外部直接传 Python 对象时兜底转字符串，HTTP 层已通过 parse_float=Decimal 拦截
        try:
            d = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValidationError(f"字段 {field} 非法数值: {value!r}") from exc
    else:
        raise ValidationError(f"字段 {field} 类型不支持: {type(value).__name__}")
    if not d.is_finite():
        raise ValidationError(f"字段 {field} 必须为有限数值: {value!r}")
    return d


def to_int(value: Any, field: str = "value", *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or value is None:
        raise ValidationError(f"字段 {field} 必须为整数")
    if isinstance(value, int):
        n = value
    elif isinstance(value, Decimal):
        if value != value.to_integral_value():
            raise ValidationError(f"字段 {field} 必须为整数: {value}")
        n = int(value)
    elif isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except InvalidOperation as exc:
            raise ValidationError(f"字段 {field} 必须为整数: {value!r}") from exc
        if not d.is_finite() or d != d.to_integral_value():
            raise ValidationError(f"字段 {field} 必须为整数: {value!r}")
        n = int(d)
    else:
        raise ValidationError(f"字段 {field} 必须为整数")
    if min_value is not None and n < min_value:
        raise ValidationError(f"字段 {field} 不能小于 {min_value}")
    return n


def quant_unit(decimals: int) -> Decimal:
    if decimals <= 0:
        return Decimal("1")
    return Decimal("1").scaleb(-decimals)


def q(value: Decimal, decimals: int) -> Decimal:
    """按币种小数位做 ROUND_HALF_UP 舍入。"""
    unit = quant_unit(decimals)
    return value.quantize(unit, rounding=ROUND_HALF_UP)


def fmt_money(value: Decimal | None, decimals: int) -> str:
    d = ZERO if value is None else q(value, decimals)
    if d == ZERO:
        d = quant_unit(decimals) * ZERO
    return f"{d:.{max(0, decimals)}f}"


def fmt_rate(value: Decimal | None, min_decimals: int = 4) -> str:
    d = ONE if value is None else value
    if not d.is_finite():
        raise ValidationError("比例或汇率必须为有限数值")
    s = format(d.normalize(), "f")
    if "." in s:
        int_part, frac_part = s.split(".", 1)
        if len(frac_part) < min_decimals:
            frac_part = frac_part.ljust(min_decimals, "0")
        return f"{int_part}.{frac_part}"
    return f"{s}.{'0' * min_decimals}" if min_decimals > 0 else s


def fmt_dec(value: Decimal) -> str:
    """无科学计数法保留完整有效精度的十进制字符串，用于数据库持久化。"""
    if not value.is_finite():
        raise ValidationError("数值必须为有限十进制数")
    s = format(value, "f")
    if s in ("-0", "-0.0"):
        return "0"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s and s != "-0" else "0"


def allocate_proportional(total: Decimal, weights: list[Decimal], decimals: int) -> list[Decimal]:
    """按权重将 total 精确拆分至 decimals 位，使用最大余数法保证分摊之和严格等于 total。"""
    if not weights:
        return []
    total_q = q(total, decimals)
    w_sum = sum(weights, ZERO)
    if w_sum <= ZERO:
        out = [quant_unit(decimals) * ZERO for _ in weights]
        out[-1] = total_q
        return out

    sign = Decimal("-1") if total_q < ZERO else ONE
    abs_total = abs(total_q)
    unit = quant_unit(decimals)
    scale = Decimal(10) ** max(0, decimals)
    total_units = int((abs_total * scale).to_integral_value(rounding=ROUND_HALF_UP))

    floors: list[int] = []
    remainders: list[tuple[Decimal, int]] = []
    for idx, w in enumerate(weights):
        exact_units = (Decimal(total_units) * w) / w_sum
        fl = int(exact_units.to_integral_value(rounding=ROUND_DOWN))
        floors.append(fl)
        remainders.append((exact_units - Decimal(fl), idx))

    diff = total_units - sum(floors)
    if diff > 0:
        remainders.sort(key=lambda pair: (-pair[0], pair[1]))
        for i in range(diff):
            floors[remainders[i][1]] += 1

    return [sign * (Decimal(u) * unit) for u in floors]


def parse_iso(value: str | None, field: str = "timestamp", *, allow_none: bool = False) -> tuple[str, int] | tuple[None, None]:
    """将 ISO-8601 字符串规范化为 UTC ISO 字符串与整数微秒时间戳。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        if allow_none:
            return None, None
        raise ValidationError(f"时间字段 {field} 不能为空")
    s = str(value).strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise ValidationError(f"时间字段 {field} 非法 ISO-8601 格式: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = dt - epoch
    ts_us = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    if dt.microsecond:
        iso = dt.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0") + "Z"
    else:
        iso = dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    return iso, ts_us


def ts_us_to_iso(ts_us: int) -> str:
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    dt = epoch + timedelta(microseconds=ts_us)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%f").rstrip("0") + "Z"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def add_days_us(ts_us: int, days: int) -> tuple[str, int]:
    due_us = ts_us + days * 86400 * 1_000_000
    return ts_us_to_iso(due_us), due_us


def period_of_iso(iso_utc: str) -> str:
    return iso_utc[:7]


def now_utc() -> tuple[str, int]:
    dt = datetime.now(timezone.utc)
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = dt - epoch
    ts_us = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), ts_us
