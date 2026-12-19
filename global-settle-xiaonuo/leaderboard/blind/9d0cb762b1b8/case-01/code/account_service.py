# -*- coding: utf-8 -*-
"""账户域服务：多资金池余额查询（支持 as_of 回溯）与 T+N 担保到期批量释放。"""
from __future__ import annotations

import sqlite3

import permissions
from ledger import POOL_PENDING, POOL_SETTLED, adjust_pool
from money import fmt_minor
from timeutil import parse_iso

_POOLS = ("pending", "settled", "frozen", "debt")


def _decimals_for(conn: sqlite3.Connection, entity_id: str, currency: str) -> int:
    row = conn.execute(
        "SELECT decimals FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
    ).fetchone()
    if row is not None:
        return int(row["decimals"])
    return 2


def _pools_from_postings(
    conn: sqlite3.Connection, entity_id: str, currency: str, as_of: str
) -> dict[str, int]:
    rows = conn.execute(
        "SELECT pool, COALESCE(SUM(delta_minor), 0) AS total FROM account_postings "
        "WHERE entity_id = ? AND currency = ? AND recorded_at <= ? GROUP BY pool",
        (entity_id, currency, as_of),
    ).fetchall()
    out = {pool: 0 for pool in _POOLS}
    for row in rows:
        out[str(row["pool"])] = int(row["total"])
    return out


def get_balance(conn: sqlite3.Connection, entity_id: str, query: dict, actor: str | None) -> tuple[int, dict]:
    currency = query.get("currency")
    if not currency:
        return 400, {"ok": False, "error": "CURRENCY_REQUIRED"}
    as_of = query.get("as_of")
    owner = permissions.entity_owner_node(conn, entity_id)
    if not permissions.can_view(conn, actor, owner):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = _decimals_for(conn, entity_id, currency)
    if as_of:
        try:
            parse_iso(as_of, "as_of")
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}
        pools = _pools_from_postings(conn, entity_id, currency, as_of)
        row = conn.execute(
            "SELECT withdrawn_minor, pending_withdrawal_minor FROM accounts "
            "WHERE entity_id = ? AND currency = ?",
            (entity_id, currency),
        ).fetchone()
        withdrawn = int(row["withdrawn_minor"]) if row else 0
        pending_withdrawal = int(row["pending_withdrawal_minor"]) if row else 0
    else:
        row = conn.execute(
            "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
        ).fetchone()
        if row is None:
            pools = {pool: 0 for pool in _POOLS}
            withdrawn = 0
            pending_withdrawal = 0
        else:
            pools = {
                "pending": int(row["pending_minor"]),
                "settled": int(row["settled_minor"]),
                "frozen": int(row["frozen_minor"]),
                "debt": int(row["debt_minor"]),
            }
            withdrawn = int(row["withdrawn_minor"])
            pending_withdrawal = int(row["pending_withdrawal_minor"])

    available = pools["settled"] - pending_withdrawal
    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_minor(pools["pending"], decimals),
        "settled_balance": fmt_minor(pools["settled"], decimals),
        "frozen_balance": fmt_minor(pools["frozen"], decimals),
        "debt_balance": fmt_minor(pools["debt"], decimals),
        "withdrawn_total": fmt_minor(withdrawn, decimals),
        "pending_withdrawal": fmt_minor(pending_withdrawal, decimals),
        "available_balance": fmt_minor(available, decimals),
    }


def release_settlements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    release_id = payload.get("release_id")
    release_until = payload.get("release_until")
    if not release_id or not release_until:
        return 400, {"ok": False, "error": "INVALID_RELEASE", "detail": "release_id/release_until 必填"}
    try:
        parse_iso(release_until, "release_until")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}
    recorded_at = payload.get("recorded_at") or release_until

    sql = (
        "SELECT * FROM settlement_items WHERE released = 0 AND due_at <= ? "
    )
    params: list = [release_until]
    country = payload.get("country")
    if country:
        sql += "AND country = ? "
        params.append(country)
    sql += "ORDER BY seq ASC"
    items = conn.execute(sql, params).fetchall()

    touched: set[str] = set()
    for item in items:
        entity_id = str(item["entity_id"])
        currency = str(item["currency"])
        decimals = int(item["decimals"])
        amount = int(item["amount_minor"])
        occurred_at = str(item["occurred_at"])
        adjust_pool(
            conn, entity_id, currency, decimals, POOL_PENDING, -amount,
            entity_type=item["entity_type"], order_id=str(item["order_id"]),
            entry_type="RELEASE", occurred_at=occurred_at, recorded_at=recorded_at,
        )
        adjust_pool(
            conn, entity_id, currency, decimals, POOL_SETTLED, amount,
            entity_type=item["entity_type"], order_id=str(item["order_id"]),
            entry_type="RELEASE", occurred_at=occurred_at, recorded_at=recorded_at,
        )
        conn.execute(
            "UPDATE settlement_items SET released = 1, release_id = ? WHERE seq = ?",
            (release_id, int(item["seq"])),
        )
        touched.add(str(item["order_id"]))

    for order_id in touched:
        remaining = conn.execute(
            "SELECT COUNT(*) AS c FROM settlement_items WHERE order_id = ? AND released = 0",
            (order_id,),
        ).fetchone()
        if int(remaining["c"]) == 0:
            conn.execute(
                "UPDATE orders SET funds_stage = 'RELEASED' WHERE order_id = ?", (order_id,)
            )

    return 200, {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": len(touched),
    }
