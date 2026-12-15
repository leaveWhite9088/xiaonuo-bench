# -*- coding: utf-8 -*-
"""多视角审计报表：组织账本、骑手对账单、商家税票预览（#26–#28）。

三个报表都严格执行 ``X-Actor-Id`` 的上下级隔离，并支持 ``?as_of=`` 历史
知晓时点还原（按分录发生时间过滤，按分录所属状态判定资金池归属）。

* **#26 组织账本**：``attribution_mode=OCCURRENCE`` 按"分录发生时的商家 / 代理"
  归属；``attribution_mode=CURRENT`` 按"当前组织树"重新归属（商户换签代理后，
  历史订单会转到新代理账上）。
* **#27 骑手对账单**：骑手本人、其所属代理与总部可见。
* **#28 商家税票预览**：商家自身、其上级代理与总部可见。
"""
from __future__ import annotations

import json
import sqlite3

import ledger
import orgs
import rules
import timeutil
from money import ZERO, fmt, to_decimal

MODE_OCCURRENCE = "OCCURRENCE"
MODE_CURRENT = "CURRENT"


class ReportError(Exception):
    """报表查询业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _entry_payload(row) -> dict:
    return {
        "entry_id": row["entry_id"],
        "order_id": row["order_id"],
        "entry_type": row["entry_type"],
        "period": row["period"],
        "currency": row["currency"],
        "merchant_id": row["merchant_id"],
        "agent_id": row["agent_id"],
        "rider_id": row["rider_id"],
        "merchant_delta": row["merchant_delta"],
        "platform_delta": row["platform_delta"],
        "agent_delta": row["agent_delta"],
        "rider_delta": row["rider_delta"],
        "tax_delta": row["tax_delta"],
        "customer_cash_delta": row["customer_cash_delta"],
        "occurred_at": row["occurred_at"],
        "recorded_at": row["recorded_at"],
        "explanation": row["explanation"],
    }


def _totals(rows) -> dict:
    totals: dict = {}
    for row in rows:
        bucket = totals.setdefault(
            row["currency"],
            {
                "merchant_delta": ZERO,
                "platform_delta": ZERO,
                "agent_delta": ZERO,
                "rider_delta": ZERO,
                "tax_delta": ZERO,
                "customer_cash_delta": ZERO,
            },
        )
        for key in (
            "merchant_delta", "platform_delta", "agent_delta", "rider_delta",
            "tax_delta", "customer_cash_delta",
        ):
            bucket[key] += to_decimal(row[key], key)
    return {
        currency: {key: fmt(value, 2) for key, value in values.items()}
        for currency, values in totals.items()
    }


# ------------------------------------------------------- #26 组织账本 --------
def org_ledger(conn: sqlite3.Connection, org_id: str, query: dict) -> tuple[int, dict]:
    """#26 组织视角账本汇总查询。"""
    actor = str(query.get("__actor__") or orgs.HQ_ID)
    mode = str(query.get("attribution_mode") or MODE_OCCURRENCE).strip().upper()
    if mode not in (MODE_OCCURRENCE, MODE_CURRENT):
        raise ReportError(400, "INVALID_REQUEST", f"attribution_mode 非法: {mode}")
    node = orgs.current_node(conn, org_id)
    if node is None:
        raise ReportError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")
    if actor != orgs.HQ_ID and org_id not in orgs.visible_nodes(conn, actor):
        raise ReportError(403, "FORBIDDEN", f"无权查看 {org_id} 的账本")

    period = query.get("period")
    as_of = query.get("as_of")
    sql = "SELECT * FROM ledger_entries WHERE 1=1"
    params: list = []
    if period:
        sql += " AND period=?"
        params.append(period)
    if as_of:
        sql += " AND occurred_ts<=?"
        params.append(timeutil.sort_key(as_of, "as_of"))
    node_type = node["node_type"]
    if mode == MODE_OCCURRENCE:
        if node_type == "MERCHANT":
            sql += " AND merchant_id=?"
            params.append(org_id)
        elif node_type == "AGENT":
            sql += " AND agent_id=?"
            params.append(org_id)
    sql += " ORDER BY occurred_ts, seq"
    rows = conn.execute(sql, params).fetchall()

    if mode == MODE_CURRENT and node_type in ("MERCHANT", "AGENT"):
        rows = _filter_current(conn, rows, org_id, node_type)
    elif node_type == "STORE":
        stores = set(orgs.descendant_ids(conn, org_id)) | {org_id}
        rows = _filter_by_store(conn, rows, stores)

    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": len(rows),
        "totals_by_currency": _totals(rows),
        "entries": [_entry_payload(row) for row in rows],
    }


def _order_stores(conn: sqlite3.Connection, order_ids) -> dict:
    if not order_ids:
        return {}
    placeholders = ",".join(["?"] * len(order_ids))
    rows = conn.execute(
        f"SELECT order_id, store_id FROM orders WHERE order_id IN ({placeholders})", list(order_ids)
    ).fetchall()
    return {row["order_id"]: row["store_id"] for row in rows}


def _filter_current(conn: sqlite3.Connection, rows, target_id: str, node_type: str):
    """按当前组织树重新归属历史分录。"""
    stores = _order_stores(conn, {row["order_id"] for row in rows})
    cache: dict = {}
    out = []
    for row in rows:
        store_id = stores.get(row["order_id"])
        if store_id is None:
            continue
        if store_id not in cache:
            cache[store_id] = orgs.store_chain(conn, store_id)
        merchant_id, agent_id = cache[store_id]
        if node_type == "MERCHANT" and merchant_id == target_id:
            out.append(row)
        elif node_type == "AGENT" and agent_id == target_id:
            out.append(row)
    return out


def _filter_by_store(conn: sqlite3.Connection, rows, stores: set):
    order_stores = _order_stores(conn, {row["order_id"] for row in rows})
    return [row for row in rows if order_stores.get(row["order_id"]) in stores]


# ---------------------------------------------------- #27 骑手对账单 --------
def rider_statement(conn: sqlite3.Connection, rider_id: str, query: dict) -> tuple[int, dict]:
    """#27 骑手收入对账单查询。"""
    actor = str(query.get("__actor__") or orgs.HQ_ID)
    if actor != orgs.HQ_ID:
        rider = orgs.rider_record(conn, rider_id)
        visible = orgs.visible_nodes(conn, actor)
        if actor != rider_id and not (rider and rider.get("agent_id") in visible):
            raise ReportError(403, "FORBIDDEN", f"无权查看 {rider_id} 的对账单")
    currency = str(query.get("currency") or "").strip().upper()
    period = query.get("period")
    as_of = query.get("as_of")
    decimals = rules.decimals_for_currency(conn, currency) if currency else 2

    sql = "SELECT * FROM ledger_entries WHERE rider_id=?"
    params: list = [rider_id]
    if currency:
        sql += " AND currency=?"
        params.append(currency)
    if period:
        sql += " AND period=?"
        params.append(period)
    if as_of:
        sql += " AND occurred_ts<=?"
        params.append(timeutil.sort_key(as_of, "as_of"))
    sql += " ORDER BY occurred_ts, seq"
    rows = conn.execute(sql, params).fetchall()

    pending = ZERO
    settled = ZERO
    total_earned = ZERO
    for row in rows:
        delta = to_decimal(row["rider_delta"], "rider_delta")
        total_earned += delta
        released_ts = row["released_ts"]
        if released_ts is not None:
            settled += delta
        else:
            pending += delta

    completed = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE rider_id=? AND status=?"
        + (" AND period=?" if False else ""),
        (rider_id, "COMPLETED"),
    ).fetchone()[0]
    cancelled = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE rider_id=? AND status=?", (rider_id, "CANCELLED")
    ).fetchone()[0]
    if period:
        completed = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE rider_id=? AND status=? AND substr(ordered_ts,1,7)=?",
            (rider_id, "COMPLETED", period),
        ).fetchone()[0]
        cancelled = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE rider_id=? AND status=? AND substr(ordered_ts,1,7)=?",
            (rider_id, "CANCELLED", period),
        ).fetchone()[0]

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": fmt(pending, decimals),
        "settled_balance": fmt(settled, decimals),
        "total_earned": fmt(total_earned, decimals),
        "completed_orders_count": int(completed),
        "cancelled_comp_count": int(cancelled),
    }


# ------------------------------------------------ #28 商家税票预览单 --------
def merchant_invoice_preview(conn: sqlite3.Connection, merchant_id: str, query: dict) -> tuple[int, dict]:
    """#28 商家月度税务与发票预览单。"""
    actor = str(query.get("__actor__") or orgs.HQ_ID)
    if actor != orgs.HQ_ID and merchant_id not in orgs.visible_nodes(conn, actor):
        raise ReportError(403, "FORBIDDEN", f"无权查看 {merchant_id} 的税票预览")
    period = str(query.get("period") or "").strip()
    if not period:
        raise ReportError(400, "INVALID_REQUEST", "period 不能为空")
    currency = str(query.get("currency") or "").strip().upper()
    as_of = query.get("as_of")
    decimals = rules.decimals_for_currency(conn, currency) if currency else 2

    sql = "SELECT * FROM ledger_entries WHERE merchant_id=? AND period=?"
    params: list = [merchant_id, period]
    if currency:
        sql += " AND currency=?"
        params.append(currency)
    if as_of:
        sql += " AND occurred_ts<=?"
        params.append(timeutil.sort_key(as_of, "as_of"))
    sql += " ORDER BY occurred_ts, seq"
    rows = conn.execute(sql, params).fetchall()

    gross_customer_paid = ZERO
    total_tax = ZERO
    net_merchant_revenue = ZERO
    tax_by_category: dict = {}
    for row in rows:
        gross_customer_paid += to_decimal(row["customer_cash_delta"], "customer_cash_delta")
        total_tax += to_decimal(row["tax_delta"], "tax_delta")
        net_merchant_revenue += to_decimal(row["merchant_delta"], "merchant_delta")
        try:
            breakdown = json.loads(row["tax_breakdown"] or "{}")
        except (TypeError, ValueError):
            breakdown = {}
        for category, amount in breakdown.items():
            tax_by_category[category] = tax_by_category.get(category, ZERO) + to_decimal(amount, "tax")

    vas_sql = "SELECT * FROM value_added_charges WHERE merchant_id=?"
    vas_params: list = [merchant_id]
    if currency:
        vas_sql += " AND currency=?"
        vas_params.append(currency)
    if as_of:
        vas_sql += " AND occurred_ts<=?"
        vas_params.append(timeutil.sort_key(as_of, "as_of"))
    vas_rows = conn.execute(vas_sql, vas_params).fetchall()
    vas_ex_tax = ZERO
    vas_tax = ZERO
    for row in vas_rows:
        if row["occurred_ts"][:7] != period:
            continue
        vas_ex_tax += to_decimal(row["amount_ex_tax"], "amount_ex_tax")
        vas_tax += to_decimal(row["tax_amount"], "tax_amount")

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt(gross_customer_paid, decimals),
        "total_tax": fmt(total_tax, decimals),
        "tax_by_category": {key: fmt(value, decimals) for key, value in tax_by_category.items()},
        "value_added_fees_ex_tax": fmt(vas_ex_tax, decimals),
        "value_added_tax": fmt(vas_tax, decimals),
        "net_merchant_revenue": fmt(net_merchant_revenue, decimals),
    }
