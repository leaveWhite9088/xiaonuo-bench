# -*- coding: utf-8 -*-
"""联合营销活动池与优惠券的报文模型（纯校验）。"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import validate as v
from core.errors import bad_request

COUPON_ISSUED = "ISSUED"
COUPON_USED = "USED"


def check_funding_ratios(platform_ratio: Decimal, agent_ratio: Decimal, merchant_ratio: Decimal, label: str) -> None:
    if platform_ratio + agent_ratio + merchant_ratio != m.ONE:
        raise bad_request("INVALID_REQUEST", f"{label} 的 platform_ratio + agent_ratio + merchant_ratio 必须等于 1")


def _categories(value) -> tuple[str, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise bad_request("INVALID_REQUEST", "allowed_categories 必须是非空字符串数组")
    return tuple(value) if value else None


@dataclass(frozen=True)
class Campaign:
    campaign_id: str
    country: str
    currency: str
    budget_cap: Decimal
    platform_ratio: Decimal
    agent_ratio: Decimal
    merchant_ratio: Decimal
    min_order_amount: Decimal
    allowed_categories: tuple[str, ...] | None
    effective_from: dt.datetime
    effective_to: dt.datetime | None
    recorded_at: dt.datetime


def parse_campaign(payload: dict) -> Campaign:
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    effective_from = v.require_time(payload, "effective_from")
    effective_to = v.optional_time(payload, "effective_to")
    if effective_to is not None and effective_to <= effective_from:
        raise bad_request("INVALID_REQUEST", "effective_to 必须晚于 effective_from")
    platform_ratio = m.parse_rate(payload.get("platform_ratio"), "platform_ratio")
    agent_ratio = m.parse_rate(payload.get("agent_ratio"), "agent_ratio")
    merchant_ratio = m.parse_rate(payload.get("merchant_ratio"), "merchant_ratio")
    check_funding_ratios(platform_ratio, agent_ratio, merchant_ratio, "活动")
    return Campaign(
        campaign_id=v.require_str(payload, "campaign_id"),
        country=v.optional_code(payload, "country"),
        currency=v.optional_code(payload, "currency"),
        budget_cap=m.parse_amount(payload.get("budget_cap"), "budget_cap"),
        platform_ratio=platform_ratio, agent_ratio=agent_ratio, merchant_ratio=merchant_ratio,
        min_order_amount=m.parse_amount(payload.get("min_order_amount", "0"), "min_order_amount"),
        allowed_categories=_categories(payload.get("allowed_categories")),
        effective_from=effective_from, effective_to=effective_to,
        recorded_at=v.optional_time(payload, "recorded_at") or effective_from,
    )


@dataclass(frozen=True)
class CouponBind:
    coupon_id: str
    campaign_id: str
    discount_amount: Decimal
    user_id: str | None
    expires_at: dt.datetime | None
    recorded_at: dt.datetime


def parse_coupon_bind(payload: dict) -> CouponBind:
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    recorded_at = v.optional_time(payload, "recorded_at")
    if recorded_at is None:
        raise bad_request("INVALID_REQUEST", "recorded_at 必须是 ISO-8601 时间字符串")
    return CouponBind(
        coupon_id=v.require_str(payload, "coupon_id"),
        campaign_id=v.require_str(payload, "campaign_id"),
        discount_amount=m.parse_positive(payload.get("discount_amount"), "discount_amount"),
        user_id=v.optional_str(payload, "user_id", max_len=64),
        expires_at=v.optional_time(payload, "expires_at"),
        recorded_at=recorded_at,
    )
