# -*- coding: utf-8 -*-
"""多视角审计报表服务：组织账本汇总、骑手收入对账单与商家月度税票预览单。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager, get_actor_id
from ledger_service import format_ledger_entry_row, query_entity_pools
from money import MAX_TS_US, ValidationError, ZERO, fmt_money, parse_iso, to_dec
from org_service import _fetch_all_org_snapshot, can_access_entity, is_ancestor_or_self, resolve_lineage, resolve_rider
from rule_service import resolve_currency_decimals


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "report_amount")


def _collect_subtree_ids(nodes_map: dict[str, dict[str, Any]], root_id: str) -> set[str]:
    children: dict[str, list[str]] = {}
    for nid, node in nodes_map.items():
        pid = node["parent_id"]
        if pid:
            children.setdefault(pid, []).append(nid)
    scope: set[str] = set()
    stack = [root_id]
    while stack:
        cur = stack.pop()
        if cur in scope:
            continue
        scope.add(cur)
        stack.extend(children.get(cur, []))
    return scope


class ReportService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        period = (query.get("period") or "").strip() or None
        mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        if mode not in ("OCCURRENCE", "CURRENT"):
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": f"非法 attribution_mode: {mode}"}

        eff_us = MAX_TS_US if as_of_us is None else as_of_us
        rec_us = MAX_TS_US if as_of_us is None else as_of_us
        actor_id = get_actor_id()

        conn = self.db.connect()
        try:
            nodes_map = _fetch_all_org_snapshot(conn, at_us=eff_us, as_of_us=rec_us)
            actor_node = nodes_map.get(actor_id)
            actor_is_hq = actor_id == "HQ" or bool(actor_node and actor_node["node_type"] == "HQ")
            root = nodes_map.get(org_id)

            if not actor_is_hq:
                if root is None or not is_ancestor_or_self(conn, actor_id, org_id, nodes_map=nodes_map):
                    return 403, {"ok": False, "error": "FORBIDDEN"}

            scope_ids = _collect_subtree_ids(nodes_map, org_id) if root is not None else {org_id}
            clauses = ["recorded_at_us <= ?"]
            params: list[Any] = [rec_us]
            if period:
                clauses.append("period = ?")
                params.append(period)
            all_rows = conn.execute(
                f"SELECT * FROM ledger_entries WHERE {' AND '.join(clauses)} ORDER BY seq ASC",
                tuple(params),
            ).fetchall()

            lineage_cache: dict[str, tuple[str | None, str | None]] = {}

            def current_lineage_of_store(sid: str | None) -> tuple[str | None, str | None]:
                if not sid:
                    return None, None
                if sid not in lineage_cache:
                    m_id, a_id, _ = resolve_lineage(conn, sid, at_us=eff_us, as_of_us=rec_us)
                    lineage_cache[sid] = (m_id, a_id)
                return lineage_cache[sid]

            matched = []
            for r in all_rows:
                if mode == "CURRENT":
                    sid = r["store_id"]
                    if sid:
                        cur_m, cur_a = current_lineage_of_store(str(sid))
                        if sid in scope_ids or (cur_m and cur_m in scope_ids) or (cur_a and cur_a in scope_ids):
                            matched.append(r)
                            continue
                    else:
                        mid = r["merchant_id"]
                        aid = r["agent_id"]
                        if (mid and mid in scope_ids) or (aid and aid in scope_ids):
                            matched.append(r)
                else:
                    sid = r["store_id"]
                    mid = r["merchant_id"]
                    aid = r["agent_id"]
                    if (
                        (root is not None and root["node_type"] == "STORE" and sid == org_id)
                        or (sid and sid in scope_ids)
                        or (mid and mid in scope_ids)
                        or (aid and aid in scope_ids)
                    ):
                        matched.append(r)

            totals_raw: dict[str, dict[str, Any]] = {}
            for r in matched:
                ccy = str(r["currency"])
                if ccy not in totals_raw:
                    totals_raw[ccy] = {
                        "decimals": int(r["currency_decimals"]),
                        "merchant_delta": ZERO,
                        "platform_delta": ZERO,
                        "agent_delta": ZERO,
                        "rider_delta": ZERO,
                        "tax_delta": ZERO,
                        "customer_cash_delta": ZERO,
                    }
                acc = totals_raw[ccy]
                acc["merchant_delta"] += _d(r["merchant_delta"])
                acc["platform_delta"] += _d(r["platform_delta"])
                acc["agent_delta"] += _d(r["agent_delta"])
                acc["rider_delta"] += _d(r["rider_delta"])
                acc["tax_delta"] += _d(r["tax_delta"])
                acc["customer_cash_delta"] += _d(r["customer_cash_delta"])

            totals_by_ccy = {
                ccy: {
                    k: fmt_money(v, info["decimals"])
                    for k, v in info.items()
                    if k != "decimals"
                }
                for ccy, info in sorted(totals_raw.items())
            }
            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": mode,
                "entry_count": len(matched),
                "totals_by_currency": totals_by_ccy,
                "entries": [format_ledger_entry_row(r) for r in matched],
            }
        finally:
            conn.close()

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        period = (query.get("period") or "").strip() or None
        actor_id = get_actor_id()
        rec_us = MAX_TS_US if as_of_us is None else as_of_us

        conn = self.db.connect()
        try:
            if not can_access_entity(conn, actor_id, rider_id, as_of_us=as_of_us):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            raw_ccy = (query.get("currency") or "").strip().upper()
            if not raw_ccy:
                rinfo = resolve_rider(conn, rider_id, at_us=as_of_us, as_of_us=as_of_us)
                if rinfo.get("country"):
                    rrow = conn.execute(
                        "SELECT settlement_currency FROM rules WHERE country=? ORDER BY seq DESC LIMIT 1",
                        (rinfo["country"],),
                    ).fetchone()
                    raw_ccy = str(rrow["settlement_currency"]) if rrow is not None else "EUR"
                else:
                    lrow = conn.execute(
                        "SELECT currency FROM ledger_entries WHERE rider_id=? LIMIT 1",
                        (rider_id,),
                    ).fetchone()
                    raw_ccy = str(lrow["currency"]) if lrow is not None else "EUR"

            dec = resolve_currency_decimals(conn, raw_ccy)
            pools = query_entity_pools(conn, rider_id, raw_ccy, as_of_us)

            clauses = ["l.rider_id = ?", "l.currency = ?", "l.recorded_at_us <= ?"]
            params: list[Any] = [rider_id, raw_ccy, rec_us]
            if period:
                clauses.append("l.period = ?")
                params.append(period)

            rows = conn.execute(
                f"""
                SELECT l.order_id, l.entry_type, l.rider_delta, o.status AS order_status
                FROM ledger_entries l
                LEFT JOIN orders o ON o.order_id = l.order_id
                WHERE {' AND '.join(clauses)}
                """,
                tuple(params),
            ).fetchall()

            total_earned = ZERO
            completed_orders: set[str] = set()
            cancelled_comp_orders: set[str] = set()
            for r in rows:
                rd = _d(r["rider_delta"])
                total_earned += rd
                if r["entry_type"] == "SETTLEMENT":
                    completed_orders.add(str(r["order_id"]))
                elif r["entry_type"] == "CANCEL_SETTLEMENT" and rd > ZERO:
                    cancelled_comp_orders.add(str(r["order_id"]))

            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": raw_ccy,
                "pending_balance": fmt_money(pools["pending_balance"], dec),
                "settled_balance": fmt_money(pools["settled_balance"], dec),
                "total_earned": fmt_money(total_earned, dec),
                "completed_orders_count": len(completed_orders),
                "cancelled_comp_count": len(cancelled_comp_orders),
            }
        finally:
            conn.close()

    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        period = (query.get("period") or "").strip()
        currency = (query.get("currency") or "").strip().upper()
        if not period or not currency:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": "缺少 period 或 currency 参数"}
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        rec_us = MAX_TS_US if as_of_us is None else as_of_us
        actor_id = get_actor_id()
        conn = self.db.connect()
        try:
            if not can_access_entity(conn, actor_id, merchant_id, as_of_us=as_of_us):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            dec = resolve_currency_decimals(conn, currency)
            lrows = conn.execute(
                """
                SELECT entry_type, customer_cash_delta, tax_delta, merchant_delta, tax_breakdown_json
                FROM ledger_entries
                WHERE merchant_id=? AND period=? AND currency=? AND recorded_at_us <= ?
                """,
                (merchant_id, period, currency, rec_us),
            ).fetchall()

            gross_paid = ZERO
            total_tax = ZERO
            net_rev = ZERO
            tax_by_cat: dict[str, Decimal] = {}
            for r in lrows:
                et = str(r["entry_type"])
                net_rev += _d(r["merchant_delta"])
                if et in ("SETTLEMENT", "CANCEL_SETTLEMENT", "REFUND"):
                    gross_paid += _d(r["customer_cash_delta"])
                    total_tax += _d(r["tax_delta"])
                    tb_raw = r["tax_breakdown_json"]
                    if tb_raw:
                        tb = json.loads(tb_raw)
                        for cat, val in tb.items():
                            tax_by_cat[str(cat)] = tax_by_cat.get(str(cat), ZERO) + _d(val)

            vas_rows = conn.execute(
                """
                SELECT amount_ex_tax, tax_amount
                FROM value_added_charges
                WHERE merchant_id=? AND period=? AND currency=? AND recorded_at_us <= ?
                """,
                (merchant_id, period, currency, rec_us),
            ).fetchall()
            vas_ex_tax = sum((_d(v["amount_ex_tax"]) for v in vas_rows), ZERO)
            vas_tax = sum((_d(v["tax_amount"]) for v in vas_rows), ZERO)

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency,
                "gross_customer_paid": fmt_money(gross_paid, dec),
                "total_tax": fmt_money(total_tax, dec),
                "tax_by_category": {k: fmt_money(v, dec) for k, v in sorted(tax_by_cat.items())},
                "value_added_fees_ex_tax": fmt_money(vas_ex_tax, dec),
                "value_added_tax": fmt_money(vas_tax, dec),
                "net_merchant_revenue": fmt_money(net_rev, dec),
            }
        finally:
            conn.close()
