# -*- coding: utf-8 -*-
"""计费纯函数：超额累进分段抽成、按权重分摊折扣、含商家自担折扣的计税。

被 engine.py（下单/完单）与 growth.py（退款/月度清算）共用，保证口径唯一。
"""
from __future__ import annotations

from decimal import Decimal
import json

from money import ZERO, fmt, quantize, to_decimal


def _sorted_tiers(tiers) -> list[dict]:
    if not tiers:
        return []
    return sorted(tiers, key=lambda t: to_decimal(t.get("min_gmv"), ZERO))


def progressive_commission_segment(tiers, prior_gmv: Decimal, current_gmv: Decimal) -> tuple[Decimal, Decimal]:
    """超额累进分段：前序有效净额 prior_gmv，本单有效净额 current_gmv。

    返回 (platform_commission, agent_commission)，均未舍入，由调用方定点。
    """
    platform = ZERO
    agent = ZERO
    if current_gmv <= 0:
        return platform, agent
    start = prior_gmv
    end = prior_gmv + current_gmv
    for tier in _sorted_tiers(tiers):
        low = to_decimal(tier.get("min_gmv"), ZERO)
        raw_high = tier.get("max_gmv")
        high = end if raw_high is None else to_decimal(raw_high, end)
        seg_start = max(start, low)
        seg_end = min(end, high)
        seg = seg_end - seg_start
        if seg > 0:
            platform += seg * to_decimal(tier.get("platform_rate"), ZERO)
            agent += seg * to_decimal(tier.get("agent_rate"), ZERO)
    return platform, agent


def progressive_commission(tiers, gmv: Decimal) -> tuple[Decimal, Decimal]:
    """对全月有效净额一次性超额累进计费（月度清算用）。"""
    return progressive_commission_segment(tiers, ZERO, gmv)


def allocate_by_weight(weights: dict[str, Decimal], total: Decimal, decimals: int) -> dict[str, Decimal]:
    """按权重把 total 分摊到各行，尾差由权重最大行吸收，保证求和严格等于 total。"""
    result = {key: ZERO for key in weights}
    total = quantize(total, decimals)
    if total <= 0 or not weights:
        return result
    weight_sum = sum(weights.values())
    if weight_sum <= 0:
        return result
    for key, weight in weights.items():
        result[key] = quantize(total * weight / weight_sum, decimals)
    diff = total - sum(result.values())
    if diff != 0:
        absorber = max(weights, key=lambda k: weights[k])
        result[absorber] = quantize(result[absorber] + diff, decimals)
    return result


def compute_tax_ex(lines, rule: dict, line_merchant_discounts: dict[str, Decimal], tax_charged,
                   fx: Decimal, decimals: int):
    """含商家自担折扣的计税。

    商家自担折扣冲减商品成交对价，从而降低税基；平台/代理补贴不降低税基。
    返回 (税额, 不含税净额, 分类税额明细, 原始商品总额, 折后商品总额)。
    """
    tax_mode = rule.get("tax_mode")
    raw_rates = rule.get("category_tax_rates")
    if isinstance(raw_rates, str):
        try:
            raw_rates = json.loads(raw_rates)
        except (TypeError, ValueError):
            raw_rates = {}
    raw_rates = raw_rates or {}
    breakdown: dict[str, Decimal] = {}
    tax_total = ZERO
    net_goods = ZERO
    goods_gross = ZERO
    effective_gross = ZERO
    for line in lines:
        category = line.get("category")
        rate_raw = raw_rates.get(category)
        if rate_raw is None:
            rate_raw = rule.get("default_tax_rate")
        rate = to_decimal(rate_raw, ZERO)
        amount = quantize(to_decimal(line.get("unit_price"), ZERO) * to_decimal(line.get("qty"), ZERO) * fx, decimals)
        discount = quantize(line_merchant_discounts.get(line.get("line_id"), ZERO), decimals)
        if discount < 0:
            discount = ZERO
        if discount > amount:
            discount = amount
        effective = amount - discount
        goods_gross += amount
        effective_gross += effective
        if tax_mode == "INCLUSIVE":
            tax_line = quantize(effective * rate / (Decimal(1) + rate), decimals)
            net_line = effective - tax_line
        else:
            tax_line = quantize(effective * rate, decimals)
            net_line = effective
        breakdown[category] = breakdown.get(category, ZERO) + tax_line
        tax_total += tax_line
        net_goods += net_line
    if tax_mode != "INCLUSIVE" and tax_charged is not None:
        charged = quantize(to_decimal(tax_charged, ZERO) * fx, decimals)
        if tax_total != ZERO:
            scale = charged / tax_total
            new_breakdown: dict[str, Decimal] = {}
            acc = ZERO
            items = list(breakdown.items())
            for idx, (cat, val) in enumerate(items):
                if idx == len(items) - 1:
                    new_breakdown[cat] = charged - acc
                else:
                    part = quantize(val * scale, decimals)
                    new_breakdown[cat] = part
                    acc += part
            breakdown = new_breakdown
        tax_total = charged
        net_goods = effective_gross
    return tax_total, net_goods, {k: fmt(v, decimals) for k, v in breakdown.items()}, goods_gross, effective_gross
