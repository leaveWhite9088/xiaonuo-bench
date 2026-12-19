# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算：退单跌破门槛后的全月佣金回补（幂等 ADJUSTMENT）。"""
from __future__ import annotations

import json
import sqlite3

from ledger import insert_ledger_entry, post_delta
from money import fmt_minor
from rules_engine import progressive_commission, resolve_rule


class _Adjustment:
    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, m, p, a):
        self.merchant_net = m
        self.platform_net = p
        self.agent_net = a
        self.rider_net = 0
        self.tax_amount = 0
        self.customer_paid = m + p + a


def settle_brackets(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    settlement_id = payload.get("settlement_id")
    country = payload.get("country")
    period = payload.get("period")
    if not settlement_id or not period:
        return 400, {"ok": False, "error": "INVALID_SETTLEMENT"}
    stored = conn.execute(
        "SELECT payload_json FROM bracket_settlements WHERE settlement_id = ? AND period = ?",
        (settlement_id, period),
    ).fetchone()
    if stored is not None:
        body = json.loads(stored["payload_json"])
        body["ok"] = True
        body["idempotent"] = True
        return 200, body

    settled_at = payload.get("settled_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or settled_at
    rule = resolve_rule(conn, country or "DE", settled_at) if country else None

    merchants = conn.execute(
        "SELECT DISTINCT merchant_id FROM orders WHERE period = ? AND status = 'COMPLETED' "
        "AND merchant_id IS NOT NULL AND (? IS NULL OR country = ?)",
        (period, country, country),
    ).fetchall()

    adjustments: list[dict] = []
    for merchant_row in merchants:
        merchant_id = str(merchant_row["merchant_id"])
        sample = conn.execute(
            "SELECT * FROM orders WHERE merchant_id = ? AND period = ? AND status='COMPLETED' LIMIT 1",
            (merchant_id, period),
        ).fetchone()
        if sample is None:
            continue
        decimals = int(sample["currency_decimals"])
        currency = str(sample["settlement_currency"])
        gmv_row = conn.execute(
            "SELECT COALESCE(SUM(MAX(gmv_net_minor - COALESCE(gmv_refunded_minor,0), 0)),0) AS s "
            "FROM orders WHERE merchant_id = ? AND period = ? AND status='COMPLETED'",
            (merchant_id, period),
        ).fetchone()
        final_gmv = int(gmv_row["s"])
        effective_rule = rule or {}
        correct_pc, correct_ac = progressive_commission(effective_rule, 0, final_gmv, decimals)

        collected = conn.execute(
            "SELECT COALESCE(SUM(platform_minor),0) AS p, COALESCE(SUM(agent_minor),0) AS a "
            "FROM commission_ledger WHERE merchant_id = ? AND period = ?",
            (merchant_id, period),
        ).fetchone()
        d_pc = correct_pc - int(collected["p"])
        d_ac = correct_ac - int(collected["a"])
        if d_pc == 0 and d_ac == 0:
            continue
        d_merchant = -(d_pc + d_ac)
        delta = _Adjustment(d_merchant, d_pc, d_ac)

        agent_row = conn.execute(
            "SELECT agent_id FROM orders WHERE merchant_id = ? AND period = ? AND status='COMPLETED' LIMIT 1",
            (merchant_id, period),
        ).fetchone()
        agent_id = agent_row["agent_id"] if agent_row else None
        insert_ledger_entry(
            conn,
            order_id=f"BRACKET_{period}_{merchant_id}",
            entry_type="ADJUSTMENT",
            period=period,
            currency=currency,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=None,
            splits=delta,
            occurred_at=settled_at,
            recorded_at=recorded_at,
            explanation="Progressive bracket monthly true-up",
        )
        post_delta(conn, merchant_id, "MERCHANT", currency, decimals, d_merchant,
                   order_id=f"BRACKET_{period}_{merchant_id}", entry_type="ADJUSTMENT",
                   occurred_at=settled_at, recorded_at=recorded_at, funds_stage="RELEASED")
        if d_pc:
            post_delta(conn, "PLATFORM", "PLATFORM", currency, decimals, d_pc,
                       order_id=f"BRACKET_{period}_{merchant_id}", entry_type="ADJUSTMENT",
                       occurred_at=settled_at, recorded_at=recorded_at, funds_stage="RELEASED")
        if d_ac and agent_id:
            post_delta(conn, agent_id, "AGENT", currency, decimals, d_ac,
                       order_id=f"BRACKET_{period}_{merchant_id}", entry_type="ADJUSTMENT",
                       occurred_at=settled_at, recorded_at=recorded_at, funds_stage="RELEASED")
        conn.execute(
            "INSERT INTO commission_ledger(order_id, refund_id, merchant_id, agent_id, period, country, "
            "currency, decimals, basis_minor, platform_minor, agent_minor, entry_kind, occurred_at, recorded_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?, 'BRACKET_TRUEDOWN', ?, ?)",
            (f"BRACKET_{period}_{merchant_id}", settlement_id, merchant_id, agent_id, period, country,
             currency, decimals, 0, d_pc, d_ac, settled_at, recorded_at),
        )
        adjustments.append(
            {
                "merchant_id": merchant_id,
                "currency": currency,
                "delta_merchant_net": fmt_minor(d_merchant, decimals),
                "delta_platform_net": fmt_minor(d_pc, decimals),
                "delta_agent_net": fmt_minor(d_ac, decimals),
            }
        )

    body = {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }
    conn.execute(
        "INSERT INTO bracket_settlements(settlement_id, country, period, payload_json, applied_at) "
        "VALUES(?,?,?,?,?)",
        (settlement_id, country, period, json.dumps(body, ensure_ascii=False), recorded_at),
    )
    return 200, body
