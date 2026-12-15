# -*- coding: utf-8 -*-
"""多视角审计报表：组织账本、骑手对账单、商家税务发票预览。"""
from __future__ import annotations

from common import ApiError, loads, try_parse_time
from db import DatabaseManager, get_actor_id
from money import ZERO, dec, fmt, quant


class ReportService:
    def __init__(self, db: DatabaseManager, orgs, accounts) -> None:
        self.db = db
        self.orgs = orgs
        self.accounts = accounts

    # ------------------------------------------------------------------ #26
    def org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        period = query.get("period")
        as_of = query.get("as_of")
        mode = str(query.get("attribution_mode") or "OCCURRENCE").upper()
        if mode not in ("OCCURRENCE", "CURRENT"):
            raise ApiError(400, "INVALID_ARGUMENT", "attribution_mode 仅支持 OCCURRENCE/CURRENT")
        with self.db.transaction(immediate=False) as conn:
            nodes = self.orgs._version_map(conn, as_of=as_of)
            org = nodes.get(org_id)
            if org is None:
                raise ApiError(404, "ORG_NOT_FOUND", f"组织节点不存在: {org_id}")
            if not self.orgs._can_view(actor, org_id, nodes):
                raise ApiError(403, "FORBIDDEN")
            children: dict[str, list[str]] = {}
            for nid, row in nodes.items():
                if row["parent_id"]:
                    children.setdefault(row["parent_id"], []).append(nid)
            subtree = {org_id}

            def collect(nid: str):
                for c in children.get(nid, []):
                    subtree.add(c)
                    collect(c)

            collect(org_id)
            rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq").fetchall()
            selected = []
            for le in rows:
                if period and le["period"] != period:
                    continue
                if as_of and le["recorded_at"] and str(le["recorded_at"]) > str(as_of):
                    continue
                include = False
                if mode == "OCCURRENCE":
                    if org["node_type"] == "HQ":
                        include = True
                    elif org["node_type"] == "STORE":
                        include = self._entry_order_store(conn, le["order_id"]) == org_id
                    else:
                        include = (le["merchant_id"] in subtree) or (le["agent_id"] in subtree)
                else:
                    if le["order_id"]:
                        store_id = self._entry_order_store(conn, le["order_id"])
                        if store_id:
                            merchant, agent = self.orgs.merchant_agent_of_store(conn, store_id)
                            include = (store_id in subtree) or (merchant in subtree) or (agent in subtree)
                    if not include and le["merchant_id"] in subtree:
                        include = True
                if include:
                    selected.append(le)
            totals: dict[str, dict] = {}
            entries = []
            for le in selected:
                cur = totals.setdefault(le["currency"], {
                    "merchant_delta": ZERO, "platform_delta": ZERO, "agent_delta": ZERO,
                    "rider_delta": ZERO, "tax_delta": ZERO, "customer_cash_delta": ZERO,
                })
                entry = {
                    "entry_id": le["entry_id"], "order_id": le["order_id"],
                    "entry_type": le["entry_type"], "period": le["period"], "currency": le["currency"],
                }
                for key, col in (("merchant_delta", "merchant_delta"), ("platform_delta", "platform_delta"),
                                 ("agent_delta", "agent_delta"), ("rider_delta", "rider_delta"),
                                 ("tax_delta", "tax_delta"), ("customer_cash_delta", "customer_cash_delta")):
                    val = dec(le[col] or "0")
                    cur[key] += val
                    entry[key] = str(val)
                entries.append(entry)
            totals_fmt = {}
            for cur, vals in totals.items():
                decimals = self._currency_decimals(conn, cur)
                totals_fmt[cur] = {k: fmt(v, decimals) for k, v in vals.items()}
        return 200, {"ok": True, "org_id": org_id, "attribution_mode": mode,
                     "entry_count": len(entries), "totals_by_currency": totals_fmt, "entries": entries}

    def _entry_order_store(self, conn, order_id: str | None):
        if not order_id:
            return None
        row = conn.execute("SELECT store_id FROM orders WHERE order_id=?", (order_id,)).fetchone()
        return row["store_id"] if row else None

    # ------------------------------------------------------------------ #27
    def rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        currency = str(query.get("currency") or "").strip().upper()
        period = query.get("period")
        as_of = query.get("as_of")
        with self.db.transaction(immediate=False) as conn:
            if not self.orgs.can_view_entity_conn(conn, actor, rider_id):
                raise ApiError(403, "FORBIDDEN")
            if not currency:
                row = conn.execute(
                    "SELECT settlement_currency FROM rules ORDER BY effective_from DESC, published_at DESC LIMIT 1"
                ).fetchone()
                currency = row["settlement_currency"] if row else "EUR"
            decimals = self._currency_decimals(conn, currency)
            balances = self.accounts._balance_values(conn, rider_id, currency, as_of)
            rows = conn.execute(
                "SELECT rider_delta, period, recorded_at FROM ledger_entries WHERE rider_id=? AND currency=?",
                (rider_id, currency),
            ).fetchall()
            total = ZERO
            for le in rows:
                if period and le["period"] != period:
                    continue
                if as_of and le["recorded_at"] and str(le["recorded_at"]) > str(as_of):
                    continue
                total += dec(le["rider_delta"] or "0")
            orders = conn.execute(
                "SELECT status, completed_at, cancelled_at, splits, rider_net_original FROM orders WHERE rider_id=?",
                (rider_id,),
            ).fetchall()
            completed = 0
            cancelled_comp = 0
            for o in orders:
                month = (o["completed_at"] or o["cancelled_at"] or "")[:7]
                if period and month != period:
                    continue
                if as_of and (o["completed_at"] or "") > as_of:
                    continue
                if o["status"] == "COMPLETED":
                    completed += 1
                elif o["status"] == "CANCELLED":
                    splits = loads(o["splits"], {}) or {}
                    if dec(splits.get("rider_net", o["rider_net_original"] or "0")) > 0:
                        cancelled_comp += 1
        return 200, {"ok": True, "rider_id": rider_id, "currency": currency,
                     "pending_balance": fmt(balances["pending_balance"], decimals),
                     "settled_balance": fmt(balances["settled_balance"], decimals),
                     "total_earned": fmt(total, decimals),
                     "completed_orders_count": completed,
                     "cancelled_comp_count": cancelled_comp}

    # ------------------------------------------------------------------ #28
    def merchant_invoice(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        actor = get_actor_id()
        period = str(query.get("period") or "").strip()
        currency = str(query.get("currency") or "").strip().upper()
        as_of = query.get("as_of")
        if not period:
            raise ApiError(400, "INVALID_ARGUMENT", "period 必填")
        with self.db.transaction(immediate=False) as conn:
            if not self.orgs.can_view_entity_conn(conn, actor, merchant_id):
                raise ApiError(403, "FORBIDDEN")
            if not currency:
                row = conn.execute(
                    "SELECT settlement_currency FROM rules ORDER BY effective_from DESC LIMIT 1"
                ).fetchone()
                currency = row["settlement_currency"] if row else "EUR"
            decimals = self._currency_decimals(conn, currency)
            orders = conn.execute(
                "SELECT * FROM orders WHERE merchant_id_at_occurrence=? AND status='COMPLETED' "
                "AND substr(completed_at,1,7)=? AND settlement_currency=?",
                (merchant_id, period, currency),
            ).fetchall()
            gross = ZERO
            tax_total = ZERO
            merchant_net = ZERO
            tax_by_category: dict[str, object] = {}
            order_ids = []
            for o in orders:
                if as_of and o["recorded_at"] and str(o["recorded_at"]) > str(as_of):
                    continue
                order_ids.append(o["order_id"])
                splits = loads(o["splits"], {}) or {}
                gross += dec(splits.get("customer_paid", "0"))
                tax_total += dec(splits.get("tax_amount", "0"))
                merchant_net += dec(splits.get("merchant_net", "0"))
                for cat, val in (loads(o["tax_breakdown"], {}) or {}).items():
                    tax_by_category[cat] = tax_by_category.get(cat, ZERO) + dec(val)
            if order_ids:
                marks = ",".join("?" for _ in order_ids)
                refunds = conn.execute(
                    f"SELECT * FROM refunds WHERE order_id IN ({marks}) AND status='APPLIED'",
                    order_ids,
                ).fetchall()
                for r in refunds:
                    if as_of and r["applied_at"] and str(r["applied_at"]) > str(as_of):
                        continue
                    gross -= dec(r["amount"] or "0")
                    tax_total -= dec(r["tax_refund"] or "0")
                    merchant_net += dec(r["merchant_delta"] or "0")
                    for cat, val in (loads(r["tax_breakdown"], {}) or {}).items():
                        tax_by_category[cat] = tax_by_category.get(cat, ZERO) - dec(val)
            vas = conn.execute(
                "SELECT * FROM value_added_charges WHERE merchant_id=? AND currency=?",
                (merchant_id, currency),
            ).fetchall()
            vas_ex = ZERO
            vas_tax = ZERO
            for v in vas:
                if period and not str(v["occurred_at"] or "")[:7] == period:
                    continue
                if as_of and v["recorded_at"] and str(v["recorded_at"]) > str(as_of):
                    continue
                vas_ex += dec(v["amount_ex_tax"])
                vas_tax += dec(v["tax_amount"])
        return 200, {
            "ok": True, "merchant_id": merchant_id, "period": period, "currency": currency,
            "gross_customer_paid": fmt(gross, decimals),
            "total_tax": fmt(tax_total, decimals),
            "tax_by_category": {k: fmt(v, decimals) for k, v in tax_by_category.items()},
            "value_added_fees_ex_tax": fmt(vas_ex, decimals),
            "value_added_tax": fmt(vas_tax, decimals),
            "net_merchant_revenue": fmt(merchant_net, decimals),
        }

    def _currency_decimals(self, conn, currency: str) -> int:
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
            "ORDER BY effective_from DESC, published_at DESC LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2
