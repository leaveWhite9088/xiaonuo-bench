# -*- coding: utf-8 -*-
"""即时生效的资金调整：已完单追加骑手补贴（#19）、商家增值服务费扣收（#23）。

两类调整都不动顾客实付（customer_cash_delta = 0），五方变动之和恒为 0，并且都走总账 + 即时入账：
收款方直接入账（先还欠款），付款方从可用余额扣、不足自动转欠款。
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import ApiError, bad_request, conflict, not_found
from core.hashing import content_hash
from db import fault_checkpoint
from domain.order import STATUS_COMPLETED
from domain.org import TYPE_AGENT, TYPE_MERCHANT
from domain.splits import FiveWaySplit
from services.ledger import ENTRY_DELIVERY_ADJUSTMENT, ENTRY_VALUE_ADDED_FEE, POST_DIRECT, EntryDraft, LedgerService
from services.orgs import OrgService
from services.order_repo import load_order
from services.rules import RuleService


def _share_ratios(payload: dict, first: str, second: str, label: str) -> tuple[Decimal, Decimal]:
    """两方共担比例：两者之和必须为 1。"""
    left = m.parse_rate(payload.get(first), first)
    right = m.parse_rate(payload.get(second), second)
    if left + right != m.ONE:
        raise bad_request("INVALID_REQUEST", f"{label} 的 {first} + {second} 必须等于 1")
    return left, right


class ChargeService:
    def __init__(self, ledger: LedgerService, rules: RuleService, orgs: OrgService) -> None:
        self.ledger = ledger
        self.rules = rules
        self.orgs = orgs

    # -------------------- #19 已完单追加骑手补贴 --------------------
    def adjust_delivery(self, conn: sqlite3.Connection, order_id: str, payload: dict) -> dict:
        adjustment_id = v.require_str(payload, "adjustment_id")
        payout = m.parse_positive(payload.get("extra_rider_payout"), "extra_rider_payout")
        platform_ratio, agent_ratio = _share_ratios(payload, "platform_share_ratio", "agent_share_ratio", "骑手补贴")
        reason = v.optional_str(payload, "reason", max_len=256)
        occurred_at = v.require_time(payload, "occurred_at")
        recorded_at = v.optional_time(payload, "recorded_at") or occurred_at
        chash = content_hash(payload, exclude=("recorded_at",))

        existing = conn.execute("SELECT content_hash FROM delivery_adjustments WHERE adjustment_id=?", (adjustment_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("ADJUSTMENT_CONFLICT", f"骑手补贴 {adjustment_id} 已存在且内容不同")
            return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id, "duplicate": True}
        order = load_order(conn, order_id)
        if order is None:
            raise not_found("ORDER_NOT_FOUND", f"订单 {order_id} 不存在")
        if order["status"] != STATUS_COMPLETED:
            raise ApiError(409, "ORDER_NOT_COMPLETED", f"订单 {order_id} 尚未完单，不能追加骑手补贴")
        if not order["rider_id"]:
            raise ApiError(409, "ORDER_HAS_NO_RIDER", f"订单 {order_id} 没有配送骑手")

        decimals = self.rules.decimals_for(conn, order["currency"])
        agent_share = m.quantize(payout * agent_ratio, decimals)       # 代理份额量化，平台兜尾差
        platform_share = payout - agent_share
        entry_id = self.ledger.post(conn, EntryDraft(
            order_id=order_id, entry_type=ENTRY_DELIVERY_ADJUSTMENT, period=tu.period(occurred_at),
            country=order["country"], currency=order["currency"], merchant_id=order["merchant_id"],
            agent_id=order["agent_id"], rider_id=order["rider_id"],
            split=FiveWaySplit.balance(merchant=m.ZERO, platform=-platform_share, agent=-agent_share, rider=payout,
                                       tax=m.ZERO, customer_paid=m.ZERO),
            decimals=decimals, occurred_at=occurred_at, recorded_at=recorded_at,
            explanation=f"Delivery adjustment {adjustment_id}: {reason or ''}".rstrip(": "),
            due_at=None, store_id=order["store_id"], ref=(ENTRY_DELIVERY_ADJUSTMENT, adjustment_id),
        ), mode=POST_DIRECT)
        conn.execute(
            "INSERT INTO delivery_adjustments(adjustment_id, order_id, extra_rider_payout, platform_share, agent_share,"
            " reason, occurred_at, recorded_at, entry_id, content_hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (adjustment_id, order_id, str(payout), str(platform_share), str(agent_share), reason, tu.key(occurred_at),
             tu.key(recorded_at), entry_id, chash),
        )
        fault_checkpoint("DELIVERY_ADJUSTMENT_POSTED")
        return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id, "duplicate": False}

    # -------------------- #23 扣收商家增值服务费 --------------------
    def value_added_charge(self, conn: sqlite3.Connection, payload: dict) -> dict:
        charge_id = v.require_str(payload, "charge_id")
        merchant_id = v.require_str(payload, "merchant_id")
        country = v.optional_code(payload, "country", required=False)
        currency = v.optional_code(payload, "currency")
        service_type = v.require_str(payload, "service_type", max_len=32)
        amount_ex_tax = m.parse_positive(payload.get("amount_ex_tax"), "amount_ex_tax")
        tax_rate = m.parse_rate(payload.get("tax_rate"), "tax_rate")
        occurred_at = v.require_time(payload, "occurred_at")
        recorded_at = v.optional_time(payload, "recorded_at") or occurred_at
        chash = content_hash(payload, exclude=("recorded_at",))

        existing = conn.execute("SELECT * FROM value_added_charges WHERE charge_id=?", (charge_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("CHARGE_CONFLICT", f"增值服务费 {charge_id} 已存在且内容不同")
            charged = Decimal(existing["amount_ex_tax"]) + Decimal(existing["tax_amount"])
            return {"ok": True, "charge_id": charge_id, "total_charged": m.fmt_money(charged, self.rules.decimals_for(conn, currency)),
                    "debt_incurred": existing["debt_incurred"], "duplicate": True}
        merchant = self.orgs.current(conn, merchant_id)
        if merchant is None or merchant.node_type != TYPE_MERCHANT:
            raise bad_request("INVALID_REQUEST", f"商家 {merchant_id} 不存在")
        agent = next((node.node_id for node in self.orgs.lineage(conn, merchant_id) if node.node_type == TYPE_AGENT), None)

        decimals = self.rules.decimals_for(conn, currency)
        tax_amount = m.quantize(amount_ex_tax * tax_rate, decimals)
        total = amount_ex_tax + tax_amount
        debt_before = self.ledger.accounts.current(conn, merchant_id, currency).debt
        entry_id = self.ledger.post(conn, EntryDraft(
            order_id=None, entry_type=ENTRY_VALUE_ADDED_FEE, period=tu.period(occurred_at), country=country or "",
            currency=currency, merchant_id=merchant_id, agent_id=agent, rider_id=None,
            split=FiveWaySplit.balance(merchant=-total, platform=amount_ex_tax, agent=m.ZERO, rider=m.ZERO,
                                       tax=tax_amount, customer_paid=m.ZERO),
            decimals=decimals, occurred_at=occurred_at, recorded_at=recorded_at,
            explanation=f"Value-added service {charge_id} ({service_type})", due_at=None, store_id=None,
            ref=(ENTRY_VALUE_ADDED_FEE, charge_id),
        ), mode=POST_DIRECT)
        debt_incurred = self.ledger.accounts.current(conn, merchant_id, currency).debt - debt_before
        conn.execute(
            "INSERT INTO value_added_charges(charge_id, merchant_id, country, currency, service_type, amount_ex_tax,"
            " tax_rate, tax_amount, debt_incurred, occurred_at, recorded_at, entry_id, content_hash)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (charge_id, merchant_id, country or "", currency, service_type, str(amount_ex_tax), str(tax_rate),
             str(tax_amount), str(debt_incurred), tu.key(occurred_at), tu.key(recorded_at), entry_id, chash),
        )
        fault_checkpoint("VALUE_ADDED_CHARGE_POSTED")
        return {"ok": True, "charge_id": charge_id, "total_charged": m.fmt_money(total, decimals),
                "debt_incurred": m.fmt_money(debt_incurred, decimals), "duplicate": False}
