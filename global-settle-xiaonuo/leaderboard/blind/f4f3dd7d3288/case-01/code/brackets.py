# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算回补（#25）。

退单跌破门槛联动：按该月最终真实有效净成交额重新核算全月应缴超额累进佣金，
与账本已收/已退佣金求差，生成幂等 ADJUSTMENT 分录（商/平台/代理三方差额之和严格为 0）。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import accounts
from contracts import resolve_contract
from db import check_stage_fault
from ledger import get_entry, write_entry
from money import fmt_money, parse_decimal, quantize
from rules import active_rule
from settlement import SplitResult, pick_commission_tier, progressive_commission


def _zero_splits(**kwargs) -> SplitResult:
    base = dict(customer_paid=Decimal("0"), merchant_net=Decimal("0"),
                platform_net=Decimal("0"), agent_net=Decimal("0"),
                rider_net=Decimal("0"), tax_amount=Decimal("0"),
                tax_breakdown={}, goods_gross=Decimal("0"), goods_net=Decimal("0"))
    base.update(kwargs)
    result = SplitResult(**base)
    result.check_conservation()
    return result


def _merchant_month_orders(conn: sqlite3.Connection, merchant_id: str, period: str):
    return conn.execute(
        """SELECT * FROM orders
           WHERE merchant_id = ? AND status = 'COMPLETED' AND substr(settled_at, 1, 7) = ?
           ORDER BY settled_at""",
        (merchant_id, period),
    ).fetchall()


def _collected_commission(conn: sqlite3.Connection, order: sqlite3.Row,
                          tiers: list[dict], decimals: int) -> tuple[Decimal, Decimal]:
    """订单实收佣金（扣除售后已回冲部分）；老单缺快照时按平档口径重估。"""
    p = parse_decimal(order["platform_comm"], allow_none=True)
    a = parse_decimal(order["agent_comm"], allow_none=True)
    if p is None or a is None:
        goods_net = parse_decimal(order["goods_net"] or "0")
        pr, ar = pick_commission_tier(tiers, Decimal("0"))
        p = quantize(goods_net * pr, decimals)
        a = quantize(goods_net * ar, decimals)
    for row in conn.execute(
        "SELECT platform_comm_claw, agent_comm_claw FROM refunds "
        "WHERE order_id = ? AND status = 'APPLIED'", (order["order_id"],)
    ).fetchall():
        p -= parse_decimal(row["platform_comm_claw"] or "0")
        a -= parse_decimal(row["agent_comm_claw"] or "0")
    return p, a


def settle_brackets(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    settlement_id = payload.get("settlement_id")
    country = payload.get("country")
    period = payload.get("period")
    if not settlement_id or not country or not period:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "settlement_id/country/period 必填"}
    existing = conn.execute(
        "SELECT adjustments_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,)).fetchone()
    if existing is not None:
        adjustments = json.loads(existing["adjustments_json"])
        return 200, {"ok": True, "settlement_id": settlement_id, "period": period,
                     "adjusted_merchants_count": len(adjustments),
                     "adjustments": adjustments, "duplicate": True}

    settled_at = payload.get("settled_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or settled_at
    rule = active_rule(conn, country, settled_at)
    if rule is None:
        return 400, {"ok": False, "error": "RULE_NOT_FOUND", "country": country}
    decimals = rule.currency_decimals
    currency = rule.settlement_currency

    merchants = conn.execute(
        """SELECT DISTINCT merchant_id FROM orders
           WHERE country = ? AND status = 'COMPLETED' AND merchant_id IS NOT NULL
             AND substr(settled_at, 1, 7) = ?""",
        (country, period),
    ).fetchall()

    adjustments: list[dict] = []
    for mrow in merchants:
        merchant_id = mrow["merchant_id"]
        orders = _merchant_month_orders(conn, merchant_id, period)
        if not orders:
            continue

        contract = resolve_contract(conn, None, merchant_id, settled_at)
        tiers = (contract.commission_tiers if contract and contract.commission_tiers
                 else rule.commission_tiers)

        effective_gmv = Decimal("0")
        collected_p = Decimal("0")
        collected_a = Decimal("0")
        for order in orders:
            base = parse_decimal(order["commission_base"] or order["goods_net"] or "0")
            refunded = parse_decimal(order["refunded_net_total"] or "0")
            effective = base - refunded
            if effective > 0:
                effective_gmv += effective
            p, a = _collected_commission(conn, order, tiers, decimals)
            collected_p += p
            collected_a += a

        due_p, due_a = progressive_commission(tiers, Decimal("0"), effective_gmv, decimals)
        delta_p = due_p - collected_p
        delta_a = due_a - collected_a
        if delta_p == 0 and delta_a == 0:
            continue
        delta_m = -(delta_p + delta_a)

        merchant_row = conn.execute(
            "SELECT agent_id FROM orders WHERE order_id = ?",(orders[-1]["order_id"],)).fetchone()
        agent_id = merchant_row["agent_id"] if merchant_row else None
        splits = _zero_splits(merchant_net=delta_m, platform_net=delta_p, agent_net=delta_a)
        check_stage_fault("FAIL_MID_BRACKETS")
        entry_id = write_entry(
            conn, order=None, entry_type="ADJUSTMENT", splits=splits,
            currency=currency, decimals=decimals, occurred_at=settled_at,
            recorded_at=recorded_at,
            explanation=f"Monthly progressive bracket reconciliation ({period})",
            ref_id=settlement_id, period=period, merchant_id=merchant_id,
            agent_id=agent_id, country=country, post_pending=False,
            ref_tag=f"period:{period}",
        )
        for entity, amount in accounts.party_entities(get_entry(conn, entry_id)):
            if amount:
                accounts.apply_settled_delta(conn, entity, currency, amount,
                                             "ADJUSTMENT", entry_id, recorded_at,
                                             debt_allowed=(entity == merchant_id))
        adjustments.append({
            "merchant_id": merchant_id,
            "currency": currency,
            "delta_merchant_net": fmt_money(delta_m, decimals),
            "delta_platform_net": fmt_money(delta_p, decimals),
            "delta_agent_net": fmt_money(delta_a, decimals),
        })

    conn.execute(
        """INSERT INTO bracket_settlements (settlement_id, country, period, adjustments_json, settled_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (settlement_id, country, period, json.dumps(adjustments), settled_at, recorded_at),
    )
    return 200, {"ok": True, "settlement_id": settlement_id, "period": period,
                 "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}
