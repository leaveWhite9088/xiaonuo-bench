# -*- coding: utf-8 -*-
"""总账 + 余额查询 + 担保期满释放。

资金池（pool）：PENDING / SETTLED / FROZEN / DEBT / WITHDRAWN / PENDING_WITHDRAWAL。
可用余额 = max(0, SETTLED - FROZEN - DEBT - PENDING_WITHDRAWAL)（提现在 SETTLED 中已冲减）。
所有分录先写 ledger_entries（五方守恒校验），再由调用方通过 funds 模块落资金池。
"""
from __future__ import annotations

from decimal import Decimal

import acct_periods
import funds
import orgs
from db import check_stage_fault
from money import ZERO, ApiError, fmt, jdump, jload, parse_ts, require_str

POOLS = ("PENDING", "SETTLED", "FROZEN", "DEBT", "WITHDRAWN", "PENDING_WITHDRAWAL")
PLATFORM = funds.PLATFORM
TAX_ENTITY = funds.TAX_ENTITY
SPLIT_KEYS = ("customer", "merchant", "platform", "agent", "rider", "tax")


def entry_id(seq: int) -> str:
    return f"LE_{seq:04d}"


def insert_entry(conn, *, order_id: str, entry_type: str, ccy: str, decimals: int, store_id, merchant_id, agent_id,
                 rider_id, splits: dict[str, Decimal], occurred_at: str, recorded_at: str, explanation: str,
                 period: str | None = None, country: str | None = None) -> int:
    """五方守恒校验后写总账行，返回 seq。splits 键：customer/merchant/platform/agent/rider/tax（带符号变动）。"""
    total = splits["merchant"] + splits["platform"] + splits["agent"] + splits["rider"] + splits["tax"]
    if total != splits["customer"]:
        raise ApiError(500, "LEDGER_IMBALANCE", f"五方不守恒 {total} != {splits['customer']}")
    if country is None:
        r = conn.execute("SELECT country FROM orders WHERE order_id=?", (order_id,)).fetchone()
        country = r["country"] if r else None
    if country is None and merchant_id:
        nv = orgs.node_version(conn, merchant_id)
        country = nv["country"] if nv else None
    # 已关账期间严禁再插入分录：自动顺延到该国第一个未关账会计月
    period = acct_periods.route_period(conn, country, period or occurred_at[:7], recorded_at[:7])
    cur = conn.execute(
        "INSERT INTO ledger_entries(order_id,entry_type,period,currency,store_id,merchant_id,agent_id,rider_id,"
        "merchant_delta,platform_delta,agent_delta,rider_delta,tax_delta,customer_cash_delta,occurred_at,"
        "recorded_at,explanation,country) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (order_id, entry_type, period, ccy, store_id, merchant_id, agent_id, rider_id,
         fmt(splits["merchant"], decimals), fmt(splits["platform"], decimals), fmt(splits["agent"], decimals),
         fmt(splits["rider"], decimals), fmt(splits["tax"], decimals), fmt(splits["customer"], decimals),
         occurred_at, recorded_at, explanation, country))
    return cur.lastrowid


def write_settlement_entry(conn, order, entry_type: str, splits: dict[str, Decimal], decimals: int,
                           occurred_at: str, recorded_at: str, explanation: str, rider_id: str | None,
                           liable: tuple | None = None) -> int:
    """订单完单/取消结清：商家、代理、骑手进待结算池，平台与税款直接入已结算。"""
    ccy = order["settlement_currency"]
    merchant_id, agent_id = liable if liable else (order["merchant_id"], order["agent_id"])
    seq = insert_entry(conn, order_id=order["order_id"], entry_type=entry_type, ccy=ccy, decimals=decimals,
                       store_id=order["store_id"], merchant_id=merchant_id, agent_id=agent_id,
                       rider_id=rider_id, splits=splits, occurred_at=occurred_at, recorded_at=recorded_at,
                       explanation=explanation)
    check_stage_fault("FAIL_MID_SETTLEMENT")
    oid, sid = order["order_id"], order["store_id"]
    funds.post(conn, seq, oid, merchant_id or "UNKNOWN_MERCHANT", "MERCHANT", sid, ccy, "PENDING", splits["merchant"], recorded_at)
    if agent_id:
        funds.post(conn, seq, oid, agent_id, "AGENT", sid, ccy, "PENDING", splits["agent"], recorded_at)
    if rider_id:
        funds.post(conn, seq, oid, rider_id, "RIDER", sid, ccy, "PENDING", splits["rider"], recorded_at)
    funds.direct(conn, seq, oid, PLATFORM, "PLATFORM", sid, ccy, splits["platform"], recorded_at)
    funds.direct(conn, seq, oid, TAX_ENTITY, "TAX", sid, ccy, splits["tax"], recorded_at)
    return seq


def entry_to_dict(r) -> dict:
    return {
        "entry_id": entry_id(r["seq"]), "order_id": r["order_id"], "entry_type": r["entry_type"],
        "period": r["period"], "currency": r["currency"], "merchant_id": r["merchant_id"],
        "agent_id": r["agent_id"], "rider_id": r["rider_id"],
        "merchant_delta": r["merchant_delta"], "platform_delta": r["platform_delta"],
        "agent_delta": r["agent_delta"], "rider_delta": r["rider_delta"], "tax_delta": r["tax_delta"],
        "customer_cash_delta": r["customer_cash_delta"], "occurred_at": r["occurred_at"],
        "recorded_at": r["recorded_at"], "explanation": r["explanation"],
    }


# ------------------------------------------------------------------ 余额
def currency_decimals(conn, ccy: str) -> int:
    row = conn.execute("SELECT currency_decimals FROM rules WHERE settlement_currency=? ORDER BY published_at DESC LIMIT 1",
                       (ccy,)).fetchone()
    if row:
        return row[0]
    return 0 if ccy == "JPY" else 2


def pools_for(conn, entity_id: str, ccy: str, as_of: str | None, store_scope: bool = False,
              period: str | None = None) -> dict[str, Decimal]:
    pools = {p: ZERO for p in POOLS}
    if as_of is None and not store_scope and period is None:
        for r in conn.execute("SELECT pool, amount FROM balances WHERE entity_id=? AND currency=?", (entity_id, ccy)).fetchall():
            pools[r["pool"]] = Decimal(r["amount"])
        return pools
    if store_scope:
        sql = "SELECT p.pool, p.amount FROM postings p WHERE p.role='MERCHANT' AND p.store_id=? AND p.currency=?"
    else:
        sql = "SELECT p.pool, p.amount FROM postings p WHERE p.entity_id=? AND p.currency=?"
    args: list = [entity_id, ccy]
    if as_of:
        sql += " AND p.recorded_at<=?"
        args.append(as_of)
    if period:
        sql += " AND p.order_id IN (SELECT order_id FROM orders WHERE period=?)"
        args.append(period)
    for r in conn.execute(sql, args).fetchall():
        pools[r["pool"]] += Decimal(r["amount"])
    return pools


def available_of(p: dict[str, Decimal]) -> Decimal:
    a = p["SETTLED"] - p["WITHDRAWN"] - p["PENDING_WITHDRAWAL"] - p["FROZEN"] - p["DEBT"]
    return a if a > 0 else ZERO


def can_view_entity(conn, actor: str, entity_id: str) -> bool:
    if entity_id in orgs.PLATFORM_ENTITIES:
        return orgs.is_super(actor)
    if orgs.node_version(conn, entity_id) is not None:
        return orgs.can_view_node(conn, actor, entity_id)
    if orgs.rider_version(conn, entity_id) is not None:
        return orgs.can_view_rider(conn, actor, entity_id)
    return orgs.is_super(actor) or actor == entity_id


def get_balance(db, actor: str, entity_id: str, query: dict) -> tuple[int, dict]:
    ccy = query.get("currency")
    as_of = parse_ts(query.get("as_of"), "as_of", allow_none=True)
    conn = db.connect()
    try:
        if not can_view_entity(conn, actor, entity_id):
            raise ApiError(403, "FORBIDDEN")
        is_platform = entity_id in orgs.PLATFORM_ENTITIES
        key = PLATFORM if is_platform else entity_id
        nv = None if is_platform else orgs.node_version(conn, entity_id)
        store_scope = nv is not None and nv["node_type"] == "STORE"
        if not ccy:
            rows = conn.execute("SELECT DISTINCT currency FROM balances WHERE entity_id=? ORDER BY currency", (key,)).fetchall()
            ccy = rows[0][0] if rows else "EUR"
        decimals = currency_decimals(conn, ccy)
        p = pools_for(conn, key, ccy, as_of, store_scope)
        return 200, {
            "ok": True, "entity_id": entity_id, "currency": ccy, "as_of": as_of,
            "pending_balance": fmt(p["PENDING"], decimals), "settled_balance": fmt(p["SETTLED"], decimals),
            "frozen_balance": fmt(p["FROZEN"], decimals), "debt_balance": fmt(p["DEBT"], decimals),
            "withdrawn_total": fmt(p["WITHDRAWN"], decimals),
            "pending_withdrawal": fmt(p["PENDING_WITHDRAWAL"], decimals),
            "available_balance": fmt(available_of(p), decimals),
        }
    finally:
        conn.close()


# ------------------------------------------------------------------ 释放
def release_order_funds(conn, order_id: str, rec: str) -> None:
    rows = conn.execute("SELECT DISTINCT entity_id, role, store_id, currency FROM postings WHERE order_id=? AND pool='PENDING'",
                        (order_id,)).fetchall()
    for r in rows:
        funds.release_pending(conn, r["entity_id"], r["role"], r["store_id"], r["currency"], order_id, rec)


def release_settlements(db, payload: dict) -> tuple[int, dict]:
    release_id = require_str(payload, "release_id")
    country = payload.get("country")
    until = parse_ts(payload.get("release_until"), "release_until")
    rec = parse_ts(payload.get("recorded_at"), "recorded_at", allow_none=True) or until
    with db.transaction() as conn:
        prev = conn.execute("SELECT response FROM release_batches WHERE release_id=?", (release_id,)).fetchone()
        if prev:
            return 200, jload(prev["response"])
        sql = "SELECT order_id FROM orders WHERE funds_stage='PENDING' AND release_due<=?"
        args: list = [until]
        if country:
            sql += " AND country=?"
            args.append(country)
        sql += " ORDER BY release_due, order_id"
        order_ids = [r["order_id"] for r in conn.execute(sql, args).fetchall()]
        for oid in order_ids:
            release_order_funds(conn, oid, rec)
            check_stage_fault("FAIL_MID_RELEASE")
            conn.execute("UPDATE orders SET funds_stage='RELEASED', released_at=? WHERE order_id=?", (rec, oid))
        resp = {"ok": True, "release_id": release_id, "released_orders_count": len(order_ids)}
        conn.execute("INSERT INTO release_batches(release_id,response) VALUES (?,?)", (release_id, jdump(resp)))
        return 200, resp
