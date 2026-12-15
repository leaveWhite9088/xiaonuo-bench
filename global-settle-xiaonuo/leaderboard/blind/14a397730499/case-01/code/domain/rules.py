# -*- coding: utf-8 -*-
"""国家清结算规则模型（不可变值对象）与报文解析。"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace
from decimal import Decimal

from core import money as m
from core import validate as v
from core.errors import bad_request

INCLUSIVE = "INCLUSIVE"     # 含税价：商品单价已含税，需按品类税率剥离
EXCLUSIVE = "EXCLUSIVE"     # 价外税：顾客在商品小计外另付税款
TAX_MODES = (INCLUSIVE, EXCLUSIVE)

DEFAULT_GOLD_BONUS_RATE = Decimal("0.10")   # 金牌骑手激励 = rider_base_fee × 10%，由平台补贴承担

# 计佣基数口径：默认取“扣除商家自担券后的不含税商品净额”；平台/代理补贴是代顾客付钱，不降低基数
BASE_NET_AFTER_MERCHANT_DISCOUNT = "NET_AFTER_MERCHANT_DISCOUNT"
BASE_GROSS_EX_TAX = "GROSS_EX_TAX"          # 切换为按券前原价的不含税净额计佣
COMMISSION_BASE_MODES = (BASE_NET_AFTER_MERCHANT_DISCOUNT, BASE_GROSS_EX_TAX)


@dataclass(frozen=True)
class CommissionTier:
    min_gmv: Decimal
    max_gmv: Decimal | None
    platform_rate: Decimal
    agent_rate: Decimal


@dataclass(frozen=True)
class Rule:
    seq: int | None                       # 规则版本行号；未落库时为 None
    rule_id: str
    country: str
    settlement_currency: str
    currency_decimals: int
    effective_from: dt.datetime
    effective_to: dt.datetime | None
    published_at: dt.datetime
    tax_mode: str
    default_tax_rate: Decimal
    category_tax_rates: dict[str, Decimal]
    settlement_delay_days: int
    commission_tiers: tuple[CommissionTier, ...]
    annual_rebate_tiers: tuple[dict, ...]
    ext_config: dict
    gold_rider_bonus_rate: Decimal
    commission_base_mode: str
    payload: dict                          # 完整原始报文（后续轮次扩展字段可无损读取）

    def tax_rate_for(self, category: str | None) -> Decimal:
        return self.category_tax_rates.get(category or "", self.default_tax_rate)

    def with_seq(self, seq: int) -> "Rule":
        return replace(self, seq=seq)


def parse_commission_tiers(items: list, field: str = "commission_tiers") -> tuple[CommissionTier, ...]:
    """阶梯必须至少一档，按 min_gmv 升序归一；max_gmv 若给出必须大于 min_gmv。"""
    if not items:
        raise bad_request("INVALID_REQUEST", f"{field} 至少需要一档")
    tiers: list[CommissionTier] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise bad_request("INVALID_REQUEST", f"{field}[{index}] 必须是 JSON 对象")
        prefix = f"{field}[{index}]"
        min_gmv = m.parse_amount(item.get("min_gmv"), f"{prefix}.min_gmv")
        max_gmv = None if item.get("max_gmv") is None else m.parse_amount(item.get("max_gmv"), f"{prefix}.max_gmv")
        if max_gmv is not None and max_gmv <= min_gmv:
            raise bad_request("INVALID_REQUEST", f"{prefix}.max_gmv 必须大于 min_gmv")
        tiers.append(CommissionTier(
            min_gmv, max_gmv,
            m.parse_rate(item.get("platform_rate"), f"{prefix}.platform_rate"),
            m.parse_rate(item.get("agent_rate"), f"{prefix}.agent_rate"),
        ))
    return tuple(sorted(tiers, key=lambda tier: tier.min_gmv))


def _parse_annual_rebate_tiers(items: list) -> tuple[dict, ...]:
    parsed = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise bad_request("INVALID_REQUEST", f"annual_rebate_tiers[{index}] 必须是 JSON 对象")
        prefix = f"annual_rebate_tiers[{index}]"
        m.parse_amount(item.get("min_annual_gmv"), f"{prefix}.min_annual_gmv")
        m.parse_rate(item.get("rebate_rate"), f"{prefix}.rebate_rate")
        parsed.append(dict(item))
    return tuple(parsed)


def parse_rule(payload: dict) -> Rule:
    """校验并归一化规则报文；非法字段一律 400。"""
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    rule_id = v.require_str(payload, "rule_id")
    country = v.optional_code(payload, "country")
    settlement_currency = v.optional_code(payload, "settlement_currency")
    currency_decimals = v.optional_int(payload, "currency_decimals", default=2, min_value=0, max_value=6)
    effective_from = v.require_time(payload, "effective_from")
    effective_to = v.optional_time(payload, "effective_to")
    if effective_to is not None and effective_to <= effective_from:
        raise bad_request("INVALID_REQUEST", "effective_to 必须晚于 effective_from")
    published_at = v.optional_time(payload, "published_at") or effective_from
    tax_mode = v.require_enum(payload, "tax_mode", TAX_MODES)

    # 兼容简写：只传 tax_rate 时等价于 default_tax_rate
    if payload.get("default_tax_rate") is None and payload.get("tax_rate") is not None:
        default_tax_rate = m.parse_rate(payload["tax_rate"], "tax_rate")
    else:
        default_tax_rate = m.parse_rate(payload.get("default_tax_rate"), "default_tax_rate")
    category_tax_rates = {
        str(category): m.parse_rate(value, f"category_tax_rates.{category}")
        for category, value in v.optional_dict(payload, "category_tax_rates").items()
    }

    settlement_delay_days = v.optional_int(payload, "settlement_delay_days", default=0, min_value=0)
    commission_tiers = parse_commission_tiers(v.optional_list(payload, "commission_tiers"))
    annual_rebate_tiers = _parse_annual_rebate_tiers(v.optional_list(payload, "annual_rebate_tiers"))
    ext_config = v.optional_dict(payload, "ext_config")
    raw_bonus = ext_config.get("gold_rider_bonus_rate")
    gold_rider_bonus_rate = DEFAULT_GOLD_BONUS_RATE if raw_bonus is None else m.parse_amount(
        raw_bonus, "ext_config.gold_rider_bonus_rate"
    )
    base_mode = ext_config.get("commission_base_mode", BASE_NET_AFTER_MERCHANT_DISCOUNT)
    if base_mode not in COMMISSION_BASE_MODES:
        raise bad_request(
            "INVALID_REQUEST", f"ext_config.commission_base_mode 必须是 {COMMISSION_BASE_MODES} 之一"
        )

    return Rule(
        seq=None, rule_id=rule_id, country=country, settlement_currency=settlement_currency,
        currency_decimals=currency_decimals, effective_from=effective_from, effective_to=effective_to,
        published_at=published_at, tax_mode=tax_mode, default_tax_rate=default_tax_rate,
        category_tax_rates=category_tax_rates, settlement_delay_days=settlement_delay_days,
        commission_tiers=commission_tiers, annual_rebate_tiers=annual_rebate_tiers,
        ext_config=dict(ext_config), gold_rider_bonus_rate=gold_rider_bonus_rate,
        commission_base_mode=base_mode, payload=dict(payload),
    )
