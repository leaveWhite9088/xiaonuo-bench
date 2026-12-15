# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖：优先级 门店协议 > 商家协议 > 国家通用规则。"""
from __future__ import annotations

import json
from typing import Any

from errors import bad_request
from money import AmountError, parse_amount

TARGET_TYPES = ("MERCHANT", "STORE")


def upsert(conn, payload: dict) -> dict:
    contract_id = (payload.get("contract_id") or "").strip()
    if not contract_id:
        raise bad_request("contract_id 缺失")
    target_id = (payload.get("target_id") or "").strip()
    if not target_id:
        raise bad_request("target_id 缺失")
    target_type = (payload.get("target_type") or "").strip().upper()
    if target_type not in TARGET_TYPES:
        raise bad_request(f"target_type 非法: {target_type!r}")

    tiers = payload.get("commission_tiers")
    if tiers is not None:
        if not isinstance(tiers, list):
            raise bad_request("commission_tiers 必须是数组")
        for tier in tiers:
            if not isinstance(tier, dict):
                raise bad_request("commission_tiers 元素必须是对象")
            try:
                parse_amount(tier.get("min_gmv", "0"), "min_gmv")
                if tier.get("max_gmv") is not None:
                    parse_amount(tier.get("max_gmv"), "max_gmv")
                parse_amount(tier.get("platform_rate", "0"), "platform_rate")
                parse_amount(tier.get("agent_rate", "0"), "agent_rate")
            except AmountError as exc:
                raise bad_request(str(exc)) from exc

    delay = payload.get("settlement_delay_days")
    if delay is not None:
        try:
            delay = int(delay)
        except (TypeError, ValueError):
            raise bad_request("settlement_delay_days 必须是整数")
        if delay < 0:
            raise bad_request("settlement_delay_days 不能为负")

    conn.execute(
        """INSERT INTO contracts
           (contract_id, target_id, target_type, commission_tiers, settlement_delay_days,
            effective_from, effective_to, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(contract_id) DO UPDATE SET
             target_id = excluded.target_id, target_type = excluded.target_type,
             commission_tiers = excluded.commission_tiers,
             settlement_delay_days = excluded.settlement_delay_days,
             effective_from = excluded.effective_from, effective_to = excluded.effective_to,
             recorded_at = excluded.recorded_at""",
        (
            contract_id, target_id, target_type,
            json.dumps(tiers, ensure_ascii=False) if tiers is not None else None,
            delay,
            payload["_effective_from"], payload["_effective_to"], payload["_recorded_at"],
        ),
    )
    return {"ok": True, "contract_id": contract_id, "target_id": target_id}


def find(conn, target_id: str, effective_at: str | None, knowledge_at: str | None):
    sql = ("SELECT * FROM contracts WHERE target_id = ? AND effective_from <= ?"
           " AND (effective_to IS NULL OR effective_to > ?)")
    params: list[Any] = [target_id, effective_at or "9999", effective_at or "9999"]
    if knowledge_at:
        sql += " AND recorded_at <= ?"
        params.append(knowledge_at)
    sql += " ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1"
    return conn.execute(sql, params).fetchone()


def resolve_terms(conn, rule_view, store_id: str | None, merchant_id: str | None,
                  effective_at: str | None, knowledge_at: str | None):
    """返回 (阶梯档位, 担保天数, 命中的协议号)；未命中协议时回落到国家规则。"""
    for target in (store_id, merchant_id):
        if not target:
            continue
        row = find(conn, target, effective_at, knowledge_at)
        if row is None:
            continue
        tiers = rule_view.commission_tiers
        if row["commission_tiers"]:
            tiers = json.loads(row["commission_tiers"])
        delay = rule_view.settlement_delay_days
        if row["settlement_delay_days"] is not None:
            delay = int(row["settlement_delay_days"])
        return tiers, delay, row["contract_id"]
    return rule_view.commission_tiers, rule_view.settlement_delay_days, None
