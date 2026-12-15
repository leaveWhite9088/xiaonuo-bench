# -*- coding: utf-8 -*-
"""投诉争议仲裁闭环（#20–#22）与增值服务费扣收（#23）。

仲裁扣罚与增值扣费一律写总账（ledger_entries）闭环，严禁只改账户表；
负向扣款把商家已释放结余扣穿时自动转入穿仓欠款池（DEBT）。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import accounts
from db import check_stage_fault
from ledger import write_entry
from money import MoneyError, fmt_money, parse_decimal, quantize
from orgs import can_view_node, current_org
from settlement import SplitResult
from timeutil import parse_ts

_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def _zero_splits(**kwargs) -> SplitResult:
    base = dict(customer_paid=Decimal("0"), merchant_net=Decimal("0"),
                platform_net=Decimal("0"), agent_net=Decimal("0"),
                rider_net=Decimal("0"), tax_amount=Decimal("0"),
                tax_breakdown={}, goods_gross=Decimal("0"), goods_net=Decimal("0"))
    base.update(kwargs)
    result = SplitResult(**base)
    result.check_conservation()
    return result


# ---------------------------------------------------------------- #20 立案冻结

def open_dispute(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    dispute_id = payload.get("dispute_id")
    merchant_id = payload.get("merchant_id")
    if not dispute_id or not merchant_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "dispute_id/merchant_id 必填"}
    existing = conn.execute(
        "SELECT status, freeze_amount FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "dispute_id": dispute_id, "status": existing["status"],
                     "frozen_amount": existing["freeze_amount"], "duplicate": True}
    if current_org(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "merchant_id": merchant_id}
    try:
        freeze_amount = parse_decimal(payload.get("freeze_amount"), "freeze_amount")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    if freeze_amount <= 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "freeze_amount 必须为正"}
    currency = payload.get("currency")
    if not currency:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "currency 必填"}
    opened_at = payload.get("opened_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or opened_at
    # ASSUME_LIABILITIES 过户生效后，关联老订单争议责任改由新商家承担
    order_id = payload.get("order_id")
    if order_id:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order is not None:
            import transfers
            resp_merchant, _ = transfers.responsible_parties(conn, order, opened_at)
            if resp_merchant and current_org(conn, resp_merchant) is not None:
                merchant_id = resp_merchant
    decimals = accounts.currency_decimals(conn, currency)

    conn.execute(
        """INSERT INTO disputes
           (dispute_id, order_id, merchant_id, currency, freeze_amount, reason,
            status, opened_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)""",
        (dispute_id, payload.get("order_id"), merchant_id, currency,
         fmt_money(freeze_amount, decimals), payload.get("reason"), opened_at, recorded_at),
    )
    # 冻结挂账（可超额挂冻风控额度，available = max(0, settled - frozen)）
    accounts.freeze(conn, merchant_id, currency, freeze_amount,
                    "DISPUTE_FREEZE", dispute_id, recorded_at)
    return 200, {"ok": True, "dispute_id": dispute_id, "status": "OPEN",
                 "frozen_amount": fmt_money(freeze_amount, decimals)}


# ---------------------------------------------------------------- #21 仲裁结案

def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict) -> tuple[int, dict]:
    dispute = conn.execute(
        "SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if dispute is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "dispute_id": dispute_id}
    if dispute["status"] == "RESOLVED":
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED",
                     "verdict": dispute["verdict"], "duplicate": True}

    verdict = (payload.get("verdict") or "").upper()
    if verdict not in _VERDICTS:
        return 400, {"ok": False, "error": "INVALID_VERDICT", "verdict": verdict}
    occurred_at = payload.get("occurred_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or occurred_at
    merchant_id = dispute["merchant_id"]
    currency = dispute["currency"]
    decimals = accounts.currency_decimals(conn, currency)
    freeze_amount = parse_decimal(dispute["freeze_amount"])

    merchant_node = current_org(conn, merchant_id)
    agent_id = merchant_node["parent_id"] if merchant_node else None

    penalty = Decimal("0")
    entry_type = "DISPUTE_RESOLVE"
    explanation = f"Dispute resolved: {verdict}"
    if verdict == "DISMISS":
        splits = _zero_splits()
    elif verdict == "MERCHANT_PENALTY":
        try:
            penalty = parse_decimal(payload.get("penalty_total"), "penalty_total")
        except MoneyError as e:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
        splits = _zero_splits(merchant_net=-penalty, platform_net=penalty)
        entry_type = "DISPUTE_PENALTY"
    else:  # SPLIT_LIABILITY：商代共担，尾差由代理侧闭合
        try:
            penalty = parse_decimal(payload.get("penalty_total"), "penalty_total")
            ratio = parse_decimal(payload.get("merchant_penalty_ratio"), "merchant_penalty_ratio")
        except MoneyError as e:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
        merchant_part = quantize(penalty * ratio, decimals)
        agent_part = penalty - merchant_part
        splits = _zero_splits(merchant_net=-merchant_part, agent_net=-agent_part,
                              platform_net=penalty)
        entry_type = "DISPUTE_PENALTY"
    check_stage_fault("FAIL_MID_RESOLVE")

    entry_id = write_entry(
        conn, order=None, entry_type=entry_type, splits=splits,
        currency=currency, decimals=decimals, occurred_at=occurred_at,
        recorded_at=recorded_at, explanation=explanation,
        ref_id=dispute_id, merchant_id=merchant_id, agent_id=agent_id,
        country=None, post_pending=False,
    )
    # 罚没直接扣已释放资金（商家扣穿转欠款）；解除全部冻结
    for entity, amount in accounts.party_entities(get_entry_safe(conn, entry_id)):
        if amount:
            accounts.apply_settled_delta(conn, entity, currency, amount,
                                         entry_type, entry_id, recorded_at,
                                         debt_allowed=(entity == merchant_id))
    accounts.unfreeze(conn, merchant_id, currency, freeze_amount,
                      "DISPUTE_UNFREEZE", dispute_id, recorded_at)

    conn.execute(
        """UPDATE disputes SET status = 'RESOLVED', verdict = ?, penalty_total = ?,
           resolved_at = ?, resolve_recorded_at = ? WHERE dispute_id = ?""",
        (verdict, fmt_money(penalty, decimals), occurred_at, recorded_at, dispute_id),
    )
    return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}


def get_entry_safe(conn, entry_id):
    from ledger import get_entry
    return get_entry(conn, entry_id)


# ---------------------------------------------------------------- #22 争议详情

def get_dispute(conn: sqlite3.Connection, actor: str, dispute_id: str, query: dict) -> tuple[int, dict]:
    dispute = conn.execute(
        "SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if dispute is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "dispute_id": dispute_id}
    if not can_view_node(conn, actor, dispute["merchant_id"]):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = query.get("as_of") or None
    status = dispute["status"]
    verdict = dispute["verdict"]
    penalty = dispute["penalty_total"]
    frozen = dispute["freeze_amount"]
    if as_of:
        as_of_dt = parse_ts(as_of)
        if dispute["resolve_recorded_at"] and parse_ts(dispute["resolve_recorded_at"]) > as_of_dt:
            status, verdict, penalty = "OPEN", None, None
            frozen = dispute["freeze_amount"]
        if parse_ts(dispute["recorded_at"]) > as_of_dt:
            return 404, {"ok": False, "error": "NOT_FOUND", "dispute_id": dispute_id}
        if status == "RESOLVED":
            frozen = fmt_money(Decimal("0"), accounts.currency_decimals(conn, dispute["currency"]))
    else:
        if status == "RESOLVED":
            frozen = fmt_money(Decimal("0"), accounts.currency_decimals(conn, dispute["currency"]))

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": dispute["order_id"],
        "merchant_id": dispute["merchant_id"],
        "currency": dispute["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": frozen,
        "penalty_total": penalty,
    }


# ---------------------------------------------------------------- #23 增值服务费

def value_added_charge(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    charge_id = payload.get("charge_id")
    merchant_id = payload.get("merchant_id")
    if not charge_id or not merchant_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "charge_id/merchant_id 必填"}
    existing = conn.execute(
        "SELECT total_charged, debt_incurred FROM value_added_charges WHERE charge_id = ?",
        (charge_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "charge_id": charge_id,
                     "total_charged": existing["total_charged"],
                     "debt_incurred": existing["debt_incurred"], "duplicate": True}
    if current_org(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "merchant_id": merchant_id}
    try:
        amount_ex = parse_decimal(payload.get("amount_ex_tax"), "amount_ex_tax")
        tax_rate = parse_decimal(payload.get("tax_rate") or "0", "tax_rate")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    currency = payload.get("currency")
    if not currency:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "currency 必填"}
    decimals = accounts.currency_decimals(conn, currency)
    tax = quantize(amount_ex * tax_rate, decimals)
    total = amount_ex + tax
    occurred_at = payload.get("occurred_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or occurred_at

    merchant_node = current_org(conn, merchant_id)
    agent_id = merchant_node["parent_id"] if merchant_node else None

    splits = _zero_splits(merchant_net=-total, platform_net=amount_ex, tax_amount=tax)
    check_stage_fault("FAIL_MID_CHARGE")
    entry_id = write_entry(
        conn, order=None, entry_type="VAS_CHARGE", splits=splits,
        currency=currency, decimals=decimals, occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added service charge: {payload.get('service_type') or ''}".strip(),
        ref_id=charge_id, merchant_id=merchant_id, agent_id=agent_id, post_pending=False,
    )
    debt_before = accounts.bucket_sum(conn, merchant_id, currency, "DEBT")
    for entity, amount in accounts.party_entities(get_entry_safe(conn, entry_id)):
        if amount:
            accounts.apply_settled_delta(conn, entity, currency, amount,
                                         "VAS_CHARGE", entry_id, recorded_at,
                                         debt_allowed=(entity == merchant_id))
    debt_after = accounts.bucket_sum(conn, merchant_id, currency, "DEBT")
    debt_incurred = debt_after - debt_before
    if debt_incurred < 0:
        debt_incurred = Decimal("0")

    conn.execute(
        """INSERT INTO value_added_charges
           (charge_id, merchant_id, country, currency, service_type, amount_ex_tax,
            tax_rate, tax_amount, total_charged, debt_incurred, occurred_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (charge_id, merchant_id, payload.get("country"), currency, payload.get("service_type"),
         str(amount_ex), str(tax_rate), fmt_money(tax, decimals), fmt_money(total, decimals),
         fmt_money(debt_incurred, decimals), occurred_at, recorded_at),
    )
    return 200, {"ok": True, "charge_id": charge_id,
                 "total_charged": fmt_money(total, decimals),
                 "debt_incurred": fmt_money(debt_incurred, decimals)}
