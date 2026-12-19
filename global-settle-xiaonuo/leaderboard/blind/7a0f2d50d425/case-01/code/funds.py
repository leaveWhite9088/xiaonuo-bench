# -*- coding: utf-8 -*-
"""资金池原子操作：分录落盘 + balances 余额缓存同步 + 穿仓欠款（DEBT）冲抵/转入规则。

调用方必须处于 db.transaction()（BEGIN IMMEDIATE）内，写锁串行化保证余额读-改-写无竞态。
"""
from __future__ import annotations

from decimal import Decimal

from money import ZERO

PLATFORM = "PLATFORM"
TAX_ENTITY = "TAX_AUTHORITY"


def pool_sum(conn, entity: str, ccy: str, pool: str) -> Decimal:
    row = conn.execute("SELECT amount FROM balances WHERE entity_id=? AND currency=? AND pool=?",
                       (entity, ccy, pool)).fetchone()
    return Decimal(row["amount"]) if row else ZERO


def post(conn, seq: int, order_id: str, entity: str, role: str, store_id, ccy: str, pool: str,
         amount: Decimal, recorded_at: str) -> None:
    """写一条资金池分录，并同步 balances 缓存。"""
    if amount == 0:
        return
    conn.execute(
        "INSERT INTO postings(entry_seq,order_id,entity_id,role,store_id,currency,pool,amount,recorded_at)"
        " VALUES (?,?,?,?,?,?,?,?,?)",
        (seq, order_id, entity, role, store_id, ccy, pool, str(amount), recorded_at))
    cur = pool_sum(conn, entity, ccy, pool) + amount
    conn.execute(
        "INSERT INTO balances(entity_id,currency,pool,amount) VALUES (?,?,?,?) "
        "ON CONFLICT(entity_id,currency,pool) DO UPDATE SET amount=excluded.amount",
        (entity, ccy, pool, str(cur)))


def credit_settled(conn, seq, order_id, entity, role, store_id, ccy, amount: Decimal, rec) -> None:
    """入账已结算池：先冲抵欠款，余额进 SETTLED。"""
    if amount <= 0:
        return
    debt = pool_sum(conn, entity, ccy, "DEBT")
    pay = min(debt, amount) if debt > 0 else ZERO
    if pay > 0:
        post(conn, seq, order_id, entity, role, store_id, ccy, "DEBT", -pay, rec)
    post(conn, seq, order_id, entity, role, store_id, ccy, "SETTLED", amount - pay, rec)


def debit_settled(conn, seq, order_id, entity, role, store_id, ccy, amount: Decimal, rec) -> Decimal:
    """从已结算池扣款；不足部分转入 DEBT（穿仓）。返回新增穿仓金额。"""
    if amount <= 0:
        return ZERO
    settled = (pool_sum(conn, entity, ccy, "SETTLED") - pool_sum(conn, entity, ccy, "WITHDRAWN")
               - pool_sum(conn, entity, ccy, "PENDING_WITHDRAWAL"))
    take = min(amount, settled) if settled > 0 else ZERO
    if take > 0:
        post(conn, seq, order_id, entity, role, store_id, ccy, "SETTLED", -take, rec)
    rest = amount - take
    if rest > 0:
        post(conn, seq, order_id, entity, role, store_id, ccy, "DEBT", rest, rec)
    return rest


def _order_pending(conn, order_id: str, entity: str, ccy: str) -> Decimal:
    rows = conn.execute("SELECT amount FROM postings WHERE order_id=? AND entity_id=? AND currency=? AND pool='PENDING'",
                        (order_id, entity, ccy)).fetchall()
    return sum((Decimal(r["amount"]) for r in rows), ZERO)


def move(conn, seq, order_id, entity, role, store_id, ccy, delta: Decimal, rec, order_pending: bool) -> Decimal:
    """按订单资金所处阶段入账/扣款。order_pending=True 时优先动用该订单在途款。返回新增穿仓额。"""
    if delta == 0:
        return ZERO
    if delta > 0:
        if order_pending:
            post(conn, seq, order_id, entity, role, store_id, ccy, "PENDING", delta, rec)
        else:
            credit_settled(conn, seq, order_id, entity, role, store_id, ccy, delta, rec)
        return ZERO
    amount = -delta
    if order_pending:
        avail = _order_pending(conn, order_id, entity, ccy)
        take = min(amount, avail) if avail > 0 else ZERO
        if take > 0:
            post(conn, seq, order_id, entity, role, store_id, ccy, "PENDING", -take, rec)
        amount -= take
    return debit_settled(conn, seq, order_id, entity, role, store_id, ccy, amount, rec) if amount > 0 else ZERO


def direct(conn, seq, order_id, entity, role, store_id, ccy, delta: Decimal, rec) -> None:
    """平台/税务科目：直接进出已结算池，允许为负。"""
    post(conn, seq, order_id, entity, role, store_id, ccy, "SETTLED", delta, rec)


def release_pending(conn, entity, role, store_id, ccy, order_id, rec, seq=0) -> Decimal:
    """把某实体在某订单下剩余在途款转入已结算池（先冲欠款）。返回结转金额。"""
    total = _order_pending(conn, order_id, entity, ccy)
    if total == 0:
        return ZERO
    post(conn, seq, order_id, entity, role, store_id, ccy, "PENDING", -total, rec)
    if total > 0:
        credit_settled(conn, seq, order_id, entity, role, store_id, ccy, total, rec)
    else:
        debit_settled(conn, seq, order_id, entity, role, store_id, ccy, -total, rec)
    return total
