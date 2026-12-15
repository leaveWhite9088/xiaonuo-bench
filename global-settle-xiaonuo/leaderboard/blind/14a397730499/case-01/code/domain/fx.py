# -*- coding: utf-8 -*-
"""多币种牌价与换汇点差（纯模型与计算）。

- `rate`：1 单位 base_currency 兑换多少 quote_currency（中间牌价，不含点差）；
- `spread_bps`：换汇点差，1 bps = 0.0001；折后牌价 effective_rate = rate × (1 − spread_bps / 10000)。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from core import money as m
from core import validate as v
from core.errors import bad_request

BPS_UNIT = Decimal("10000")


@dataclass(frozen=True)
class FxRate:
    base_currency: str
    quote_currency: str
    rate: Decimal
    spread_bps: int
    effective_date: str          # YYYY-MM-DD
    recorded_at: dt.datetime


def is_date(text: object) -> bool:
    if not isinstance(text, str) or len(text) != 10 or text[4] != "-" or text[7] != "-":
        return False
    try:
        dt.date(int(text[:4]), int(text[5:7]), int(text[8:10]))
    except ValueError:
        return False
    return True


def require_date(value: object, field: str) -> str:
    if not is_date(value):
        raise bad_request("INVALID_REQUEST", f"{field} 必须是 YYYY-MM-DD")
    return value


def parse_fx_rate(payload: dict) -> FxRate:
    """校验并归一化牌价报文；非法字段一律 400。"""
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    base = v.optional_code(payload, "base_currency")
    quote = v.optional_code(payload, "quote_currency")
    if base == quote:
        raise bad_request("INVALID_REQUEST", "base_currency 与 quote_currency 不能相同")
    rate = m.parse_positive(payload.get("rate"), "rate")
    spread = v.optional_int(payload, "spread_bps", default=0, min_value=0, max_value=9999)
    return FxRate(
        base_currency=base, quote_currency=quote, rate=rate, spread_bps=spread,
        effective_date=require_date(payload.get("effective_date"), "effective_date"),
        recorded_at=v.optional_time(payload, "recorded_at") or dt.datetime.combine(
            dt.date.fromisoformat(require_date(payload.get("effective_date"), "effective_date")), dt.time.min,
            tzinfo=dt.timezone.utc),
    )


def effective_rate(rate: Decimal, spread_bps: int) -> Decimal:
    """扣除换汇点差后的牌价（不量化，由使用方按目标币种小数位取整）。"""
    return rate * (m.ONE - Decimal(spread_bps) / BPS_UNIT)
