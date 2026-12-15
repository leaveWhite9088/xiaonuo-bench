# -*- coding: utf-8 -*-
"""多视角审计报表（#26 组织账本 / #27 骑手对账单 / #28 商家税票预览）。

全部严格执行 X-Actor-Id 上下级隔离（越权 403），支持 ?as_of= 历史知晓时点还原。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import accounts
from money import fmt_money, parse_decimal
from orgs import ancestors_of, can_view_node, current_org, current_rider, org_at
from timeutil import parse_ts


def _serialize_entry(e: sqlite3.Row) -> dict:
    return {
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
    }


def _ancestors_at(conn: sqlite3.Connection, node_id: str | None,
                  business_time: str | None) -> set[str]:
    """业务发生时点的祖先链（沿 effective_from <= t 的父指针）。"""
    seen: set[str] = set()
    current = node_id
    for _ in range(16):
        if not current:
            break
        row = org_at(conn, current, business_time)
        if row is None or not row["parent_id"]:
            break
        parent = row["parent_id"]
        if parent in seen or parent == current:
            break
        seen.add(parent)
        current = parent
    return seen


# ---------------------------------------------------------------- #26 组织账本

def org_ledger(conn: sqlite3.Connection, actor: str, org_id: str, query: dict) -> tuple[int, dict]:
    node = current_org(conn, org_id)
    if node is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "org_id": org_id}
    if not can_view_node(conn, actor, org_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    period = query.get("period") or None
    as_of = query.get("as_of") or None
    as_of_dt = parse_ts(as_of) if as_of else None
    mode = (query.get("attribution_mode") or "OCCURRENCE").upper()
    if mode not in {"OCCURRENCE", "CURRENT"}:
        return 400, {"ok": False, "error": "INVALID_ATTRIBUTION_MODE"}

    totals: dict[str, dict[str, Decimal]] = {}
    entries_out: list[dict] = []
    count = 0
    for e in conn.execute("SELECT * FROM ledger_entries ORDER BY rowid").fetchall():
        if as_of_dt is not None and parse_ts(e["recorded_at"]) > as_of_dt:
            continue
        if period is not None and e["period"] != period:
            continue
        if mode == "OCCURRENCE":
            merchant_id = e["merchant_id"]
            agent_id = e["agent_id"]
            store_id = e["store_id"]
            anc = _ancestors_at(conn, merchant_id, e["occurred_at"]) if merchant_id else set()
            anc |= _ancestors_at(conn, agent_id, e["occurred_at"]) if agent_id else set()
        else:
            store_id = e["store_id"]
            store_now = current_org(conn, store_id) if store_id else None
            merchant_id = (store_now["parent_id"] if store_now else None) or e["merchant_id"]
            merchant_now = current_org(conn, merchant_id) if merchant_id else None
            agent_id = (merchant_now["parent_id"] if merchant_now else None) or e["agent_id"]
            anc = ancestors_of(conn, merchant_id) if merchant_id else set()
            anc |= ancestors_of(conn, agent_id) if agent_id else set()

        hit = org_id in {merchant_id, agent_id, store_id} or org_id in anc
        if not hit:
            continue
        count += 1
        bucket = totals.setdefault(e["currency"], {
            "merchant_delta": Decimal("0"), "platform_delta": Decimal("0"),
            "agent_delta": Decimal("0"), "rider_delta": Decimal("0"),
            "tax_delta": Decimal("0"), "customer_cash_delta": Decimal("0"),
        })
        for k in bucket:
            bucket[k] += parse_decimal(e[k])
        entries_out.append(_serialize_entry(e))

    totals_out = {}
    for ccy, sums in totals.items():
        decimals = accounts.currency_decimals(conn, ccy)
        totals_out[ccy] = {k: fmt_money(v, decimals) for k, v in sums.items()}
    return 200, {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": mode,
        "entry_count": count,
        "totals_by_currency": totals_out,
        "entries": entries_out,
    }


# ---------------------------------------------------------------- #27 骑手对账单

def rider_statement(conn: sqlite3.Connection, actor: str, rider_id: str,
                    query: dict) -> tuple[int, dict]:
    profile = current_rider(conn, rider_id)
    has_activity = conn.execute(
        "SELECT 1 FROM ledger_entries WHERE rider_id = ? LIMIT 1", (rider_id,)).fetchone()
    has_orders = conn.execute(
        "SELECT 1 FROM orders WHERE rider_id = ? LIMIT 1", (rider_id,)).fetchone()
    if profile is None and not has_activity and not has_orders:
        return 404, {"ok": False, "error": "NOT_FOUND", "rider_id": rider_id}

    if actor != rider_id:
        if profile is not None and profile["agent_id"]:
            if not can_view_node(conn, actor, profile["agent_id"]):
                return 403, {"ok": False, "error": "FORBIDDEN"}
        else:
            if not can_view_node(conn, actor, rider_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = query.get("as_of") or None
    as_of_dt = parse_ts(as_of) if as_of else None
    currency = query.get("currency")
    if not currency:
        row = conn.execute(
            "SELECT currency FROM ledger_entries WHERE rider_id = ? ORDER BY rowid DESC LIMIT 1",
            (rider_id,)).fetchone()
        currency = row["currency"] if row else None
    decimals = accounts.currency_decimals(conn, currency) if currency else 2

    pending = Decimal("0")
    settled = Decimal("0")
    total_earned = Decimal("0")
    completed = 0
    cancelled_comp = 0
    if currency:
        sums = accounts.all_bucket_sums(conn, rider_id, currency, as_of)
        pending = sums["PENDING"]
        settled = sums["SETTLED"]
    for e in conn.execute(
        "SELECT * FROM ledger_entries WHERE rider_id = ?", (rider_id,)
    ).fetchall():
        if currency and e["currency"] != currency:
            continue
        if as_of_dt is not None and parse_ts(e["recorded_at"]) > as_of_dt:
            continue
        total_earned += parse_decimal(e["rider_delta"])
    for o in conn.execute(
        "SELECT status, settled_recorded_at FROM orders WHERE rider_id = ?", (rider_id,)
    ).fetchall():
        if as_of_dt is not None and (not o["settled_recorded_at"]
                                     or parse_ts(o["settled_recorded_at"]) > as_of_dt):
            continue
        if o["status"] == "COMPLETED":
            completed += 1
    # 取消补偿单数：CANCELLATION 分录中骑手变动为正的取消单（空跑/留存配送费）
    for e in conn.execute(
        """SELECT DISTINCT order_id, rider_delta, recorded_at FROM ledger_entries
           WHERE rider_id = ? AND entry_type = 'CANCELLATION'""",
        (rider_id,),
    ).fetchall():
        if as_of_dt is not None and parse_ts(e["recorded_at"]) > as_of_dt:
            continue
        if parse_decimal(e["rider_delta"]) > 0:
            cancelled_comp += 1

    return 200, {
        "ok": True,
        "rider_id": rider_id,
        "currency": currency,
        "pending_balance": fmt_money(pending, decimals),
        "settled_balance": fmt_money(settled, decimals),
        "total_earned": fmt_money(total_earned, decimals),
        "completed_orders_count": completed,
        "cancelled_comp_count": cancelled_comp,
    }


# ---------------------------------------------------------------- #28 商家税票预览

def invoice_preview(conn: sqlite3.Connection, actor: str, merchant_id: str,
                    query: dict) -> tuple[int, dict]:
    if current_org(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "merchant_id": merchant_id}
    if not can_view_node(conn, actor, merchant_id):
        return 403, {"ok": False, "error": "FORBIDDEN"}
    period = query.get("period")
    if not period:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "period 必填"}
    as_of = query.get("as_of") or None
    as_of_dt = parse_ts(as_of) if as_of else None

    currency = query.get("currency")
    if not currency:
        row = conn.execute(
            "SELECT settlement_currency FROM orders WHERE merchant_id = ? "
            "AND settlement_currency IS NOT NULL ORDER BY rowid DESC LIMIT 1",
            (merchant_id,)).fetchone()
        currency = row["settlement_currency"] if row else "EUR"
    decimals = accounts.currency_decimals(conn, currency)

    gross_customer = Decimal("0")
    total_tax = Decimal("0")
    net_merchant = Decimal("0")
    vas_ex = Decimal("0")
    vas_tax = Decimal("0")
    for e in conn.execute(
        "SELECT * FROM ledger_entries WHERE merchant_id = ? AND period = ? AND currency = ?",
        (merchant_id, period, currency),
    ).fetchall():
        if as_of_dt is not None and parse_ts(e["recorded_at"]) > as_of_dt:
            continue
        if e["entry_type"] in ("SETTLEMENT", "CANCELLATION"):
            gross_customer += parse_decimal(e["customer_cash_delta"])
            total_tax += parse_decimal(e["tax_delta"])
        elif e["entry_type"] == "REFUND":
            total_tax += parse_decimal(e["tax_delta"])
        elif e["entry_type"] == "VAS_CHARGE":
            vas_ex += parse_decimal(e["platform_delta"])
            vas_tax += parse_decimal(e["tax_delta"])
        net_merchant += parse_decimal(e["merchant_delta"])

    tax_by_cat: dict[str, Decimal] = {}
    for o in conn.execute(
        """SELECT tax_breakdown_json FROM orders
           WHERE merchant_id = ? AND status IN ('COMPLETED', 'CANCELLED')
             AND substr(settled_at, 1, 7) = ?""",
        (merchant_id, period),
    ).fetchall():
        for cat, amt in json.loads(o["tax_breakdown_json"] or "{}").items():
            tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + parse_decimal(amt)
    for r in conn.execute(
        """SELECT r.tax_by_category_json FROM refunds r
           JOIN orders o ON o.order_id = r.order_id
           WHERE o.merchant_id = ? AND r.status = 'APPLIED'
             AND substr(r.refunded_at, 1, 7) = ?""",
        (merchant_id, period),
    ).fetchall():
        for cat, amt in json.loads(r["tax_by_category_json"] or "{}").items():
            tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) - parse_decimal(amt)

    return 200, {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_money(gross_customer, decimals),
        "total_tax": fmt_money(total_tax, decimals),
        "tax_by_category": {k: fmt_money(v, decimals) for k, v in tax_by_cat.items()},
        "value_added_fees_ex_tax": fmt_money(vas_ex, decimals),
        "value_added_tax": fmt_money(vas_tax, decimals),
        "net_merchant_revenue": fmt_money(net_merchant, decimals),
    }
