# -*- coding: utf-8 -*-
"""定点货币原语。

全链路禁止使用二进制浮点参与金额运算：
  * 解析层：只接受十进制字符串 / 整数；JSON 浮点字面量仅在入口处立即转成十进制字符串；
  * 运算层：一律 ``decimal.Decimal`` + ``ROUND_HALF_UP``；
  * 存储层：金额以 **整数微单位（1e-6）** 落库，保证 SQLite 侧 SUM 聚合精确无误差，
    同时兼容 0 位小数币种（JPY）与 2 位小数币种（EUR/SGD）。
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
import re

MICRO_SCALE = 6
MICRO = Decimal(10) ** MICRO_SCALE
ZERO = Decimal("0")

_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


class MoneyError(ValueError):
    """金额解析或取值非法（由服务层映射为 HTTP 400）。"""


def parse_decimal(value, field: str = "amount") -> Decimal:
    """把请求字段解析为 Decimal；非法输入抛 MoneyError。"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        raise MoneyError(f"{field} 类型非法: bool")
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        # JSON 数字字面量：仅在入口转成十进制字符串，之后绝不参与浮点运算
        return Decimal(repr(value))
    if isinstance(value, str):
        text = value.strip()
        if not _DECIMAL_RE.match(text):
            raise MoneyError(f"{field} 不是合法十进制数: {value!r}")
        try:
            return Decimal(text)
        except InvalidOperation as exc:  # pragma: no cover - 正则已兜底
            raise MoneyError(f"{field} 不是合法十进制数: {value!r}") from exc
    raise MoneyError(f"{field} 类型非法: {type(value).__name__}")


def parse_non_negative(value, field: str = "amount") -> Decimal:
    amount = parse_decimal(value, field)
    if amount < ZERO:
        raise MoneyError(f"{field} 不能为负数: {value!r}")
    return amount


def parse_positive(value, field: str = "amount") -> Decimal:
    amount = parse_decimal(value, field)
    if amount <= ZERO:
        raise MoneyError(f"{field} 必须为正数: {value!r}")
    return amount


def quantizer(decimals: int) -> Decimal:
    return Decimal(1).scaleb(-int(decimals))


def round_money(value: Decimal, decimals: int) -> Decimal:
    """按币种小数位做四舍五入（ROUND_HALF_UP，财务惯例）。"""
    return Decimal(value).quantize(quantizer(decimals), rounding=ROUND_HALF_UP)


def to_micro(value: Decimal) -> int:
    return int((Decimal(value) * MICRO).to_integral_value(rounding=ROUND_HALF_UP))


def from_micro(micro: int) -> Decimal:
    return Decimal(int(micro)) / MICRO


def fmt(value: Decimal, decimals: int) -> str:
    """输出定点十进制字符串：固定小数位、绝不出现科学计数法、绝不出现 -0.00。"""
    quantized = round_money(Decimal(value), decimals)
    if quantized == ZERO:
        quantized = ZERO.quantize(quantizer(decimals))
    return format(quantized, "f")


def fmt_micro(micro: int, decimals: int) -> str:
    return fmt(from_micro(micro), decimals)


def dec_str(value: Decimal) -> str:
    """用于持久化/回显的十进制字符串（保留原始小数位，不做二次舍入）。"""
    return format(Decimal(value), "f")


def allocate_by_largest_remainder(items: list[tuple[str, Decimal]], target: Decimal, decimals: int) -> dict[str, Decimal]:
    """把 ``target`` 按权重 ``items`` 分摊到各键，保证分摊结果之和严格等于 target。

    采用最大余数法：先向下取整，再把剩余最小货币单位按余数从大到小逐个补齐。
    """
    scale = Decimal(10) ** int(decimals)
    target_units = int((Decimal(target) * scale).to_integral_value(rounding=ROUND_HALF_UP))
    weights = [(key, Decimal(weight)) for key, weight in items]
    total = sum((w for _, w in weights), ZERO)

    if not weights:
        return {}
    if total <= ZERO:
        # 权重全为 0：全部落在第一个键上，保证守恒
        out = {key: ZERO for key, _ in weights}
        out[weights[0][0]] = Decimal(target_units) / scale
        return out

    quotas: list[list] = []
    for key, weight in weights:
        exact = weight * Decimal(target_units) / total
        base = int(exact.to_integral_value(rounding=ROUND_DOWN))
        quotas.append([key, base, exact - Decimal(base)])

    diff = target_units - sum(q[1] for q in quotas)
    order = sorted(range(len(quotas)), key=lambda i: (-quotas[i][2], quotas[i][0]))
    idx = 0
    while diff > 0:
        quotas[order[idx % len(order)]][1] += 1
        diff -= 1
        idx += 1
    while diff < 0:
        # 极端取整溢出时从基数最大的项回扣
        victim = max(range(len(quotas)), key=lambda i: (quotas[i][1], quotas[i][0]))
        if quotas[victim][1] <= 0:
            break
        quotas[victim][1] -= 1
        diff += 1

    return {key: Decimal(base) / scale for key, base, _ in quotas}
