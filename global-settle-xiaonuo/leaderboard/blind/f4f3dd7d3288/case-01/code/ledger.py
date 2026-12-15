# -*- coding: utf-8 -*-
"""五方分录账本：入账、T+N 担保释放、订单拆解解释。

账户资金池余额逻辑已迁移至 accounts.py（append-only 流水驱动）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal

import accounts
import periods as periods_mod
from money import fmt_money, parse_decimal
from orgs import can_view_order, org_at
from rules import get_rule_by_id
from timeutil import add_days, parse_ts, period_of


def _next_entry_id(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "INSERT INTO counters (name, value) VALUES ('ledger_entry', 1) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1 RETURNING value"
    ).fetchone()
    return f"LE_{int(row[0]):04d}"


def write_entry(conn: sqlite3.Connection, *, order: sqlite3.Row | None, entry_type: str,
                splits, currency: str, decimals: int, occurred_at: str, recorded_at: str,
                explanation: str, ref_id: str | None = None, period: str | None = None,
                merchant_id: str | None = None, agent_id: str | None = None,
                rider_id: str | None = None, store_id: str | None = None,
                country: str | None = None, post_pending: bool = True,
                ref_tag: str | None = None) -> str:
    """写入一条五方分录；调用方须保证 splits 已守恒。

    post_pending=True 时同步把各方变动计入 PENDING 担保池（结算类分录）；
    退款/罚没/扣费等已释放资金调整由各自模块显式记账（传 False）。
    若自然归属月已关账，自动顺延路由至第一个未关账会计月（严禁改写封存期间）。
    """
    entry_id = _next_entry_id(conn)
    occurred_dt = parse_ts(occurred_at)
    order_id = order["order_id"] if order is not None else (ref_id or entry_id)
    country_val = country or (order["country"] if order is not None else None)
    natural_period = period or period_of(occurred_dt)
    routed_period = periods_mod.resolve_open_period(conn, country_val, natural_period, recorded_at)
    conn.execute(
        """INSERT INTO ledger_entries
           (entry_id, order_id, entry_type, period, country, currency,
            store_id, merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
            customer_cash_delta, occurred_at, recorded_at, explanation, ref_tag)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            entry_id, order_id, entry_type, routed_period, country_val,
            currency,
            store_id or (order["store_id"] if order is not None else None),
            merchant_id or (order["merchant_id"] if order is not None else None),
            agent_id or (order["agent_id"] if order is not None else None),
            rider_id if rider_id is not None else (order["rider_id"] if order is not None else None),
            fmt_money(splits.merchant_net, decimals),
            fmt_money(splits.platform_net, decimals),
            fmt_money(splits.agent_net, decimals),
            fmt_money(splits.rider_net, decimals),
            fmt_money(splits.tax_amount, decimals),
            fmt_money(splits.customer_paid, decimals),
            occurred_at, recorded_at, explanation, ref_tag,
        ),
    )
    if post_pending:
        entry = conn.execute(
            "SELECT * FROM ledger_entries WHERE entry_id = ?", (entry_id,)).fetchone()
        accounts.post_entry_to_pending(conn, entry, recorded_at)
    return entry_id


def get_entry(conn: sqlite3.Connection, entry_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM ledger_entries WHERE entry_id = ?", (entry_id,)).fetchone()


# ---------------------------------------------------------------- T+N 释放

def entry_due(conn: sqlite3.Connection, entry: sqlite3.Row, until_dt: datetime) -> bool:
    """担保期判定：订单解析后担保天数（协议覆盖优先）+ 业务完成时间 <= 截止时点。"""
    order = conn.execute(
        "SELECT rule_id, delay_days FROM orders WHERE order_id = ?", (entry["order_id"],)
    ).fetchone()
    delay = None
    if order is not None and order["delay_days"] is not None:
        delay = int(order["delay_days"])
    if delay is None:
        rule = get_rule_by_id(conn, order["rule_id"] if order else entry["order_id"])
        delay = rule.settlement_delay_days if rule else 0
    return add_days(parse_ts(entry["occurred_at"]), delay) <= until_dt


def release_settlements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    from db import check_stage_fault

    release_id = payload.get("release_id")
    country = payload.get("country")
    release_until = payload.get("release_until")
    recorded_at = payload.get("recorded_at") or release_until
    if not release_id or not country or not release_until:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "release_id/country/release_until 必填"}
    until_dt = parse_ts(release_until)
    if until_dt is None:
        return 400, {"ok": False, "error": "INVALID_TIME", "release_until": release_until}

    existing = conn.execute(
        "SELECT released_orders_count FROM release_batches WHERE release_id = ?", (release_id,)
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "release_id": release_id,
                     "released_orders_count": int(existing["released_orders_count"]), "duplicate": True}

    rows = conn.execute(
        """SELECT e.* FROM ledger_entries e JOIN orders o ON o.order_id = e.order_id
           WHERE e.released = 0 AND e.country = ?
             AND e.entry_type IN ('SETTLEMENT', 'CANCELLATION', 'REFUND', 'DELIVERY_ADJUSTMENT')""",
        (country,),
    ).fetchall()

    released_orders: set[str] = set()
    for row in rows:
        if entry_due(conn, row, until_dt):
            conn.execute(
                "UPDATE ledger_entries SET released = 1, release_id = ?, release_recorded_at = ? "
                "WHERE entry_id = ?",
                (release_id, recorded_at, row["entry_id"]),
            )
            # 资金 PENDING -> SETTLED；商家有欠款时新释放款自动优先冲抵
            accounts.settle_entry(conn, row, recorded_at, ref_kind="RELEASE", ref_id=release_id)
            released_orders.add(row["order_id"])
    check_stage_fault("FAIL_MID_RELEASE")

    count = len(released_orders)
    conn.execute(
        """INSERT INTO release_batches (release_id, country, release_until, recorded_at, released_orders_count)
           VALUES (?, ?, ?, ?, ?)""",
        (release_id, country, release_until, recorded_at, count),
    )
    return 200, {"ok": True, "release_id": release_id, "released_orders_count": count}


# ---------------------------------------------------------------- 订单解释

def explain_order(conn: sqlite3.Connection, actor: str, order_id: str, query: dict) -> tuple[int, dict]:
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if order is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "order_id": order_id}
    if not can_view_order(conn, actor, order):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = query.get("as_of") or None
    as_of_dt = parse_ts(as_of) if as_of else None

    events = conn.execute(
        "SELECT * FROM order_events WHERE order_id = ? ORDER BY rowid", (order_id,)
    ).fetchall()
    if as_of_dt is not None:
        events = [e for e in events if parse_ts(e["recorded_at"]) <= as_of_dt]
        if not events:
            return 404, {"ok": False, "error": "NOT_FOUND", "order_id": order_id}

    status = events[-1]["status_after"] if events else order["status"]

    entries = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY rowid", (order_id,)
    ).fetchall()
    if as_of_dt is not None:
        entries = [e for e in entries if parse_ts(e["recorded_at"]) <= as_of_dt]

    def entry_released(e) -> bool:
        if not e["released"]:
            return False
        if as_of_dt is None:
            return True
        rel_at = e["release_recorded_at"]
        return bool(rel_at) and parse_ts(rel_at) <= as_of_dt

    if not entries:
        funds_stage = "UNSETTLED"
    elif all(entry_released(e) for e in entries):
        funds_stage = "RELEASED"
    else:
        funds_stage = "PENDING"

    rule = get_rule_by_id(conn, order["rule_id"])
    decimals = rule.currency_decimals if rule else accounts.currency_decimals(
        conn, order["settlement_currency"] or order["order_currency"] or "EUR")

    splits = json.loads(order["splits_json"]) if order["splits_json"] else None
    if splits is None or (as_of_dt is not None and status == "CREATED"):
        splits = {
            "customer_paid": fmt_money(Decimal("0"), decimals),
            "merchant_net": fmt_money(Decimal("0"), decimals),
            "platform_net": fmt_money(Decimal("0"), decimals),
            "agent_net": fmt_money(Decimal("0"), decimals),
            "rider_net": fmt_money(Decimal("0"), decimals),
            "tax_amount": fmt_money(Decimal("0"), decimals),
        }
    tax_breakdown = json.loads(order["tax_breakdown_json"]) if order["tax_breakdown_json"] else {}

    occurred = order["settled_at"] or order["ordered_at"]
    store_at = org_at(conn, order["store_id"], occurred)
    merchant_at_occ = store_at["parent_id"] if store_at else order["merchant_id"]
    merchant_row_at = org_at(conn, merchant_at_occ, occurred) if merchant_at_occ else None
    agent_at_occ = merchant_row_at["parent_id"] if merchant_row_at else order["agent_id"]
    store_now = org_at(conn, order["store_id"], None)
    current_merchant = store_now["parent_id"] if store_now else order["merchant_id"]
    merchant_now = org_at(conn, current_merchant, None) if current_merchant else None
    current_agent = merchant_now["parent_id"] if merchant_now else order["agent_id"]

    ledger_list = []
    for e in entries:
        ledger_list.append({
            "entry_id": e["entry_id"],
            "order_id": e["order_id"],
            "entry_type": e["entry_type"],
            "period": e["period"],
            "currency": e["currency"],
            "merchant_id": e["merchant_id"],
            "agent_id": e["agent_id"],
            "rider_id": e["rider_id"],
            "merchant_delta": e["merchant_delta"],
            "platform_delta": e["platform_delta"],
            "agent_delta": e["agent_delta"],
            "rider_delta": e["rider_delta"],
            "tax_delta": e["tax_delta"],
            "customer_cash_delta": e["customer_cash_delta"],
            "occurred_at": e["occurred_at"],
            "recorded_at": e["recorded_at"],
            "explanation": e["explanation"],
        })

    return 200, {
        "ok": True,
        "order_id": order_id,
        "status": status,
        "funds_stage": funds_stage,
        "as_of": as_of,
        "settlement_currency": order["settlement_currency"] or order["order_currency"],
        "fx_rate_used": order["fx_rate"] or "1.0000",
        "rule_id_used": order["rule_id"],
        "attribution": {
            "store_id": order["store_id"],
            "merchant_id_at_occurrence": merchant_at_occ,
            "agent_id_at_occurrence": agent_at_occ,
            "current_merchant_id": current_merchant,
            "current_agent_id": current_agent,
        },
        "tax_breakdown": tax_breakdown,
        "net_splits": splits,
        "ledger_entries": ledger_list,
    }
