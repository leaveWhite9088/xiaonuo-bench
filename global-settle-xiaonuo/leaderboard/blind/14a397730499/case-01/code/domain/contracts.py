# -*- coding: utf-8 -*-
"""商家 / 门店专属协议模型：覆盖阶梯费率与担保期，优先级 门店协议 > 商家协议 > 国家通用规则。"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, replace

from core import validate as v
from core.errors import bad_request
from domain.org import TYPE_MERCHANT, TYPE_STORE
from domain.rules import CommissionTier, parse_commission_tiers

CONTRACT_TARGET_TYPES = (TYPE_MERCHANT, TYPE_STORE)


@dataclass(frozen=True)
class Contract:
    seq: int | None                       # 协议版本行号；未落库时为 None
    contract_id: str
    target_id: str
    target_type: str
    commission_tiers: tuple[CommissionTier, ...]
    settlement_delay_days: int
    effective_from: dt.datetime
    effective_to: dt.datetime | None
    recorded_at: dt.datetime

    def with_seq(self, seq: int) -> "Contract":
        return replace(self, seq=seq)


def parse_contract(payload: dict) -> Contract:
    """校验并归一化协议报文；非法字段一律 400。"""
    if not isinstance(payload, dict):
        raise bad_request("INVALID_REQUEST", "请求体必须是 JSON 对象")
    contract = Contract(
        seq=None,
        contract_id=v.require_str(payload, "contract_id"),
        target_id=v.require_str(payload, "target_id"),
        target_type=v.require_enum(payload, "target_type", CONTRACT_TARGET_TYPES),
        commission_tiers=parse_commission_tiers(v.optional_list(payload, "commission_tiers")),
        settlement_delay_days=v.optional_int(payload, "settlement_delay_days", default=0, min_value=0),
        effective_from=v.require_time(payload, "effective_from"),
        effective_to=v.optional_time(payload, "effective_to"),
        recorded_at=v.require_time(payload, "recorded_at"),
    )
    if contract.effective_to is not None and contract.effective_to <= contract.effective_from:
        raise bad_request("INVALID_REQUEST", "effective_to 必须晚于 effective_from")
    return contract
