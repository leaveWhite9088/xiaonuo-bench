# -*- coding: utf-8 -*-
"""Round 2 多视角审计报表：组织账本、骑手对账单、商家发票预览。

全部严格遵守 X-Actor-Id 上下级隔离，并支持 as_of 历史知晓时点还原。
"""
from __future__ import annotations

from decimal import Decimal

from db import get_actor_id
from money import ZERO, fmt, quantize, to_decimal


def _now_iso() -> str:
    from engine import _now_iso as _n
    return _n()


def _loads(value, default=None):
    from engine import _loads as _l
    return _l(value, default)


def parse_ts(value):
    from engine import parse_ts as _p
    return _p(value)


_LEDGER_FIELDS = ("merchant_delta", "platform_delta", "agent_delta", "rider_delta", "tax_delta", "customer_cash_delta")


class ReportingEngine:
    def __init__(self, db, engine) -> None:
        self.db = db
        self.engine = engine

    def _subtree_ids(self, conn, org_id: str) -> set[str]:
        nodes = {org_id}
        frontier = [org_id]
        while frontier:
            current = frontier.pop()
            rows = conn.execute("SELECT node_id FROM org_nodes WHERE parent_id=?", (current,)).fetchall()
            for row in rows:
                if row["node_id"] not in nodes:
                    nodes.add(row["node_id"])
                    frontier.append(row["node_id"])
        return nodes

    # ------------------------------------------------------------------
    # #26 组织视角账本汇总查询
    # ------------------------------------------------------------------
    def org_ledger(self, org_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        period = query.get("period")
        as_of = query.get("as_of")
        mode = (query.get("attribution_mode") or "OCCURRENCE").upper()
        target = parse_ts(as_of) if as_of else None
        with self.engine._read() as conn:
            node = self.engine._node(conn, org_id)
            if node is None:
                return 404, {"ok": False, "error": "NOT_FOUND"}
            if not self.engine._is_allowed(conn, actor, org_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            nodes = self._subtree_ids(conn, org_id)
            rows = conn.execute("SELECT * FROM ledger_entries ORDER BY id").fetchall()
            totals: dict[str, dict[str, Decimal]] = {}
            entries = []
            for row in rows:
                if period and row["period"] != period:
                    continue
                occurred = parse_ts(row["occurred_at"])
                if target is not None and occurred is not None and occurred > target:
                    continue
                merchant_id = row["merchant_id"]
                agent_id = row["agent_id"]
                rider_id = row["rider_id"]
                if mode == "CURRENT" and row["order_id"]:
                    order = conn.execute("SELECT * FROM orders WHERE order_id=?", (row["order_id"],)).fetchone()
                    if order is not None:
                        merchant_id, agent_id = self.engine._annotate(conn, order["store_id"])
                if not (merchant_id in nodes or agent_id in nodes or rider_id in nodes):
                    continue
                currency = row["currency"]
                bucket = totals.setdefault(currency, {key: ZERO for key in _LEDGER_FIELDS})
                for key in _LEDGER_FIELDS:
                    bucket[key] += to_decimal(row[key], ZERO)
                entries.append({
                    "entry_id": row["entry_id"], "order_id": row["order_id"], "entry_type": row["entry_type"],
                    "period": row["period"], "currency": row["currency"], "merchant_id": merchant_id,
                    "agent_id": agent_id, "rider_id": rider_id,
                    **{key: row[key] for key in _LEDGER_FIELDS},
                    "occurred_at": row["occurred_at"],
                })
            totals_out = {}
            for currency, bucket in totals.items():
                decimals = self.engine._decimals_for_currency(conn, currency)
                totals_out[currency] = {key: fmt(value, decimals) for key, value in bucket.items()}
            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": mode,
                "entry_count": len(entries),
                "totals_by_currency": totals_out,
                "entries": entries,
            }

    # ------------------------------------------------------------------
    # #27 骑手收入对账单查询
    # ------------------------------------------------------------------
    def rider_statement(self, rider_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        currency = query.get("currency")
        period = query.get("period")
        as_of = query.get("as_of")
        target = parse_ts(as_of) if as_of else None
        with self.engine._read() as conn:
            rider = conn.execute("SELECT * FROM riders WHERE rider_id=?", (rider_id,)).fetchone()
            if rider is None:
                return 404, {"ok": False, "error": "RIDER_NOT_FOUND"}
            if not (actor == rider_id or self.engine._is_allowed(conn, actor, rider["agent_id"])):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            rows = conn.execute("SELECT * FROM ledger_entries WHERE rider_id=?", (rider_id,)).fetchall()
            pending = ZERO
            settled = ZERO
            completed_orders = set()
            cancelled_orders = set()
            for row in rows:
                if currency and row["currency"] != currency:
                    continue
                if period and row["period"] != period:
                    continue
                occurred = parse_ts(row["occurred_at"])
                if target is not None and occurred is not None and occurred > target:
                    continue
                delta = to_decimal(row["rider_delta"], ZERO)
                if row["funds_stage"] == "SETTLED":
                    settled += delta
                else:
                    pending += delta
                if row["entry_type"] == "SETTLEMENT" and delta != 0:
                    completed_orders.add(row["order_id"])
                if row["entry_type"] == "CANCELLATION" and delta != 0:
                    cancelled_orders.add(row["order_id"])
            decimals = self.engine._decimals_for_currency(conn, currency) if currency else 2
            total = pending + settled
            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": currency,
                "pending_balance": fmt(pending, decimals),
                "settled_balance": fmt(settled, decimals),
                "total_earned": fmt(total, decimals),
                "completed_orders_count": len(completed_orders),
                "cancelled_comp_count": len(cancelled_orders),
            }

    # ------------------------------------------------------------------
    # #28 商家月度税务与发票预览单
    # ------------------------------------------------------------------
    def invoice_preview(self, merchant_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        period = query.get("period")
        currency = query.get("currency")
        if not period or not currency:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 period/currency"}
        as_of = query.get("as_of")
        target = parse_ts(as_of) if as_of else None
        with self.engine._read() as conn:
            if not self.engine._is_allowed(conn, actor, merchant_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            decimals = self.engine._decimals_for_currency(conn, currency)
            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE merchant_id=? AND period=? AND currency=? ORDER BY id",
                (merchant_id, period, currency),
            ).fetchall()
            gross_paid = ZERO
            total_tax = ZERO
            net_revenue = ZERO
            tax_by_category: dict[str, Decimal] = {}
            for row in rows:
                occurred = parse_ts(row["occurred_at"])
                if target is not None and occurred is not None and occurred > target:
                    continue
                if row["entry_type"] in ("SETTLEMENT", "CANCELLATION", "REFUND"):
                    gross_paid += to_decimal(row["customer_cash_delta"], ZERO)
                    total_tax += to_decimal(row["tax_delta"], ZERO)
                    net_revenue += to_decimal(row["merchant_delta"], ZERO)
                    if row["entry_type"] in ("SETTLEMENT", "CANCELLATION"):
                        settlement = conn.execute("SELECT tax_breakdown FROM settlements WHERE order_id=?", (row["order_id"],)).fetchone()
                        if settlement is not None:
                            for cat, value in (_loads(settlement["tax_breakdown"], {}) or {}).items():
                                tax_by_category[cat] = tax_by_category.get(cat, ZERO) + to_decimal(value, ZERO)
            vac_rows = conn.execute(
                "SELECT * FROM value_added_charges WHERE merchant_id=? AND period_month=? AND currency=?", (merchant_id, period, currency)
            ).fetchall()
            vac_ex_tax = sum((to_decimal(r["amount_ex_tax"], ZERO) for r in vac_rows), ZERO)
            vac_tax = sum((to_decimal(r["tax_amount"], ZERO) for r in vac_rows), ZERO)
            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency,
                "gross_customer_paid": fmt(gross_paid, decimals),
                "total_tax": fmt(total_tax, decimals),
                "tax_by_category": {cat: fmt(value, decimals) for cat, value in tax_by_category.items()},
                "value_added_fees_ex_tax": fmt(vac_ex_tax, decimals),
                "value_added_tax": fmt(vac_tax, decimals),
                "net_merchant_revenue": fmt(net_revenue, decimals),
            }
