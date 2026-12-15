# -*- coding: utf-8 -*-
"""多视角审计报表（#26–#28）：组织账本汇总、骑手对账单与商家税票预览。

全部执行 X-Actor-Id 上下级隔离（祖先链放行）并支持 as_of 知晓时点还原。
"""
from __future__ import annotations

import json

from db import DatabaseManager, get_actor_id
from errors import bad_request, forbidden, not_found
from money import ZERO, dec_str, fmt, parse_dec
from timeutil import ts


class ReportService:
    def __init__(self, dbm: DatabaseManager, org) -> None:
        self.dbm = dbm
        self.org = org

    # ---------------- #26 组织视角账本汇总 ----------------
    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period = query.get("period")
        as_of = query.get("as_of")
        mode = (query.get("attribution_mode") or "OCCURRENCE").upper()

        with self.dbm.transaction(immediate=False) as conn:
            if self.org.node_state(conn, org_id) is None:
                raise not_found("ORG_NOT_FOUND")
            actor = get_actor_id()
            if actor != "HQ" and actor not in self.org.ancestor_chain(conn, org_id):
                raise forbidden()

            subtree = self._subtree(conn, org_id)
            scoped_orders = self._scoped_order_ids(conn, subtree, mode)
            rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq").fetchall()

            totals: dict[str, dict[str, object]] = {}
            entries_view = []
            count = 0
            for row in rows:
                if period and row["period"] != period:
                    continue
                if as_of:
                    rat = ts(row["recorded_at"] or "")
                    if rat is None or rat > ts(as_of):
                        continue
                if not self._entry_in_scope(row, scoped_orders, subtree):
                    continue
                count += 1
                cur = row["currency"] or "???"
                bucket = totals.setdefault(cur, {k: ZERO for k in (
                    "merchant_delta", "platform_delta", "agent_delta", "rider_delta",
                    "tax_delta", "customer_cash_delta")})
                for k in bucket:
                    bucket[k] += parse_dec(row[k] or "0", k)
                entries_view.append(self._entry_view(row))

            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": mode,
                "entry_count": count,
                "totals_by_currency": {
                    cur: {k: fmt(v, self._decimals_conn(conn, cur)) for k, v in bucket.items()}
                    for cur, bucket in totals.items()
                },
                "entries": entries_view,
            }

    # ---------------- #27 骑手收入对账单 ----------------
    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        currency = query.get("currency")
        period = query.get("period")
        as_of = query.get("as_of")

        with self.dbm.transaction(immediate=False) as conn:
            rider = self.org.rider_state_at(conn, rider_id, None)
            if rider is None and not conn.execute(
                    "SELECT 1 FROM orders WHERE rider_id = ? LIMIT 1", (rider_id,)).fetchone():
                raise not_found("RIDER_NOT_FOUND")
            actor = get_actor_id()
            if actor != "HQ" and actor != rider_id:
                allowed = False
                if rider and rider.get("agent_id"):
                    allowed = actor == rider["agent_id"] or \
                        actor in self.org.ancestor_chain(conn, rider["agent_id"])
                if not allowed:
                    raise forbidden()

            if not currency:
                if rider and rider.get("country"):
                    row = conn.execute(
                        "SELECT settlement_currency FROM rules WHERE country = ? LIMIT 1",
                        (rider["country"],),
                    ).fetchone()
                    currency = row["settlement_currency"] if row else "EUR"
                else:
                    currency = "EUR"
            decimals = self._decimals_conn(conn, currency)

            acct = conn.execute(
                "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                (rider_id, currency),
            ).fetchone()
            pending = parse_dec(acct["pending"], "p") if acct else ZERO
            settled = parse_dec(acct["settled"], "s") if acct else ZERO

            rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE rider_id = ? ORDER BY seq", (rider_id,)
            ).fetchall()
            earned = ZERO
            completed = 0
            cancelled_comp = 0
            for row in rows:
                if row["currency"] != currency:
                    continue
                if period and row["period"] != period:
                    continue
                if as_of:
                    rat = ts(row["recorded_at"] or "")
                    if rat is None or rat > ts(as_of):
                        continue
                delta = parse_dec(row["rider_delta"] or "0", "rider_delta")
                if delta > 0:
                    earned += delta
                if row["entry_type"] == "SETTLEMENT":
                    completed += 1
                if row["entry_type"] == "CANCELLATION" and delta > 0:
                    cancelled_comp += 1
            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": currency,
                "pending_balance": fmt(pending, decimals),
                "settled_balance": fmt(settled, decimals),
                "total_earned": fmt(earned, decimals),
                "completed_orders_count": completed,
                "cancelled_comp_count": cancelled_comp,
            }

    # ---------------- #28 商家月度税务与发票预览单 ----------------
    def merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        period = query.get("period")
        currency = query.get("currency")
        as_of = query.get("as_of")
        if not period:
            raise bad_request("MISSING_PERIOD", "query parameter period is required")

        with self.dbm.transaction(immediate=False) as conn:
            if self.org.node_state(conn, merchant_id) is None:
                raise not_found("MERCHANT_NOT_FOUND")
            actor = get_actor_id()
            if actor != "HQ" and actor not in self.org.ancestor_chain(conn, merchant_id):
                raise forbidden()

            orders = conn.execute(
                """SELECT order_id, tax_breakdown_json, refund_state_json, currency_decimals,
                          settlement_currency
                   FROM orders WHERE merchant_id_at = ? AND period = ?
                     AND status IN ('COMPLETED', 'CANCELLED')""",
                (merchant_id, period),
            ).fetchall()

            gross_customer = ZERO
            tax_by_cat: dict[str, object] = {}
            refunded_tax_total = ZERO
            order_currency = currency
            decimals = 2
            for o in orders:
                if currency and o["settlement_currency"] and o["settlement_currency"] != currency:
                    continue
                order_currency = o["settlement_currency"] or currency
                decimals = o["currency_decimals"] or 2
                state = json.loads(o["refund_state_json"]) if o["refund_state_json"] else {}
                refunded = state.get("refunded") or {}
                cash_row = conn.execute(
                    """SELECT customer_cash_delta FROM ledger_entries
                       WHERE order_id = ? AND entry_type IN ('SETTLEMENT','CANCELLATION')
                       ORDER BY seq LIMIT 1""",
                    (o["order_id"],),
                ).fetchone()
                gross_customer += parse_dec(cash_row["customer_cash_delta"] or "0", "c") \
                    - parse_dec(refunded.get("customer", "0"), "c")
                refunded_tax_total += parse_dec(refunded.get("tax", "0"), "t")
                for cat, tax_s in (json.loads(o["tax_breakdown_json"] or "{}") or {}).items():
                    tax_by_cat[cat] = parse_dec(str(tax_by_cat.get(cat, "0")), "t") + parse_dec(tax_s, "tax")
            total_tax = sum((parse_dec(str(v), "t") for v in tax_by_cat.values()), ZERO) - refunded_tax_total

            vas_ex = vas_tax = ZERO
            for v in conn.execute(
                    "SELECT * FROM vas_charges WHERE merchant_id = ?",
                    (merchant_id,)).fetchall():
                if currency and v["currency"] != currency:
                    continue
                if (v["occurred_at"] or "")[:7] != period:
                    continue
                if as_of and ts(v["recorded_at"] or "") and ts(v["recorded_at"]) > ts(as_of):
                    continue
                vas_ex += parse_dec(v["amount_ex_tax"], "e")
                vas_tax += parse_dec(v["tax_amount"], "t")

            net_revenue = ZERO
            for row in conn.execute(
                    "SELECT * FROM ledger_entries WHERE merchant_id = ? ORDER BY seq",
                    (merchant_id,)).fetchall():
                if row["period"] != period:
                    continue
                if currency and row["currency"] != currency:
                    continue
                if as_of:
                    rat = ts(row["recorded_at"] or "")
                    if rat is None or rat > ts(as_of):
                        continue
                net_revenue += parse_dec(row["merchant_delta"] or "0", "m")

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency or order_currency,
                "gross_customer_paid": fmt(gross_customer, decimals),
                "total_tax": fmt(total_tax, decimals),
                "tax_by_category": {c: fmt(parse_dec(str(v), "t"), decimals)
                                    for c, v in tax_by_cat.items()},
                "value_added_fees_ex_tax": fmt(vas_ex, decimals),
                "value_added_tax": fmt(vas_tax, decimals),
                "net_merchant_revenue": fmt(net_revenue, decimals),
            }

    # ---------------- 辅助 ----------------
    def _subtree(self, conn, org_id: str) -> set[str]:
        states = {}
        rows = conn.execute("SELECT * FROM org_node_events ORDER BY seq").fetchall()
        for row in rows:
            nid = row["node_id"]
            key = (ts(row["effective_from"] or "") or ts("1970-01-01T00:00:00Z"), row["seq"])
            if nid not in states or key > states[nid][0]:
                states[nid] = (key, row["parent_id"])
        children: dict[str, list[str]] = {}
        for nid, (_, parent) in states.items():
            if parent:
                children.setdefault(parent, []).append(nid)
        out = {org_id}
        stack = [org_id]
        while stack:
            cur = stack.pop()
            for ch in children.get(cur, []):
                if ch not in out:
                    out.add(ch)
                    stack.append(ch)
        return out

    def _scoped_order_ids(self, conn, subtree: set[str], mode: str) -> set[str]:
        out = set()
        for row in conn.execute(
                "SELECT order_id, store_id, merchant_id_at, agent_id_at FROM orders").fetchall():
            if row["store_id"] in subtree:
                out.add(row["order_id"])
                continue
            if mode == "OCCURRENCE":
                if row["merchant_id_at"] in subtree or row["agent_id_at"] in subtree:
                    out.add(row["order_id"])
            else:  # CURRENT：按门店当前归属链
                chain = self.org.ancestor_chain(conn, row["store_id"])
                if any(n in subtree for n in chain):
                    out.add(row["order_id"])
        return out

    @staticmethod
    def _entry_in_scope(row, scoped_orders: set[str], subtree: set[str]) -> bool:
        if row["order_id"] in scoped_orders:
            return True
        if row["merchant_id"] in subtree or row["agent_id"] in subtree:
            return True
        return False

    @staticmethod
    def _entry_view(row) -> dict:
        return {
            "entry_id": row["entry_id"], "order_id": row["order_id"],
            "entry_type": row["entry_type"], "period": row["period"],
            "currency": row["currency"],
            "merchant_id": row["merchant_id"], "agent_id": row["agent_id"],
            "rider_id": row["rider_id"],
            "merchant_delta": row["merchant_delta"], "platform_delta": row["platform_delta"],
            "agent_delta": row["agent_delta"], "rider_delta": row["rider_delta"],
            "tax_delta": row["tax_delta"], "customer_cash_delta": row["customer_cash_delta"],
            "occurred_at": row["occurred_at"], "recorded_at": row["recorded_at"],
            "explanation": row["explanation"],
        }

    @staticmethod
    def _decimals_conn(conn, currency: str | None) -> int:
        if not currency:
            return 2
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2
