# -*- coding: utf-8 -*-
"""多视角审计报表服务模块：组织账本（OCCURRENCE / CURRENT）、骑手对账单与商家月度税票预览。"""
from __future__ import annotations

from decimal import Decimal
import json

from db import DatabaseManager, get_actor_id
from ledger_service import LedgerService
from money import (
    ZERO,
    ForbiddenError,
    NotFoundError,
    ValidationError,
    canonical_ts,
    fmt_money,
    to_decimal,
)
from org_service import OrgService
from rule_service import RuleService

VALID_ATTR_MODES = frozenset({"OCCURRENCE", "CURRENT"})


class ReportService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgService,
        rule_service: RuleService,
        ledger_service: LedgerService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service
        self.ledger_service = ledger_service

    # -------------------- #26 组织视角账本汇总查询 --------------------

    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict]:
        org_id = (org_id or "").strip()
        period = (query.get("period") or "").strip() or None
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None
        attr_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        if attr_mode not in VALID_ATTR_MODES:
            raise ValidationError(f"Invalid attribution_mode: {attr_mode}")

        actor_id = get_actor_id()

        with self.db.read_connection() as conn:
            nodes = self.org_service.load_org_snapshot(conn, as_of_ts=as_of_ts)
            target = nodes.get(org_id)
            if target is None:
                raise NotFoundError(f"Org node not found: {org_id}")
            if not self.org_service._is_hq_actor(actor_id, nodes) and not self.org_service._is_ancestor_or_self(
                actor_id, org_id, nodes
            ):
                raise ForbiddenError(f"Actor {actor_id} cannot view ledger of {org_id}")

            clauses: list[str] = []
            params: list[str] = []
            if period:
                clauses.append("period = ?")
                params.append(period)
            if as_of_ts is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_ts)

            ntype = target["node_type"]

            # OCCURRENCE 模式直接走 SQL 索引过滤，避免全表扫描
            if attr_mode == "OCCURRENCE" and ntype != "HQ":
                if ntype == "AGENT":
                    clauses.append("agent_id = ?")
                    params.append(org_id)
                elif ntype == "MERCHANT":
                    clauses.append("merchant_id = ?")
                    params.append(org_id)
                elif ntype == "STORE":
                    clauses.append("store_id = ?")
                    params.append(org_id)

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM ledger_entries {where_sql} ORDER BY seq ASC",
                params,
            ).fetchall()

            # CURRENT 模式基于当前组织快照（单次加载，零 N+1）进行归属映射过滤
            matched_rows = []
            if attr_mode == "CURRENT" and ntype != "HQ":
                store_cache: dict[str, tuple[str | None, str | None]] = {}
                for r in rows:
                    sid = r["store_id"] or ""
                    if sid:
                        if sid not in store_cache:
                            store_cache[sid] = self.org_service.resolve_store_ancestry(conn, sid, snapshot=nodes)
                        c_merch, c_agent = store_cache[sid]
                        if ntype == "STORE" and sid == org_id:
                            matched_rows.append(r)
                        elif ntype == "MERCHANT" and (c_merch or r["merchant_id"]) == org_id:
                            matched_rows.append(r)
                        elif ntype == "AGENT" and (c_agent or r["agent_id"]) == org_id:
                            matched_rows.append(r)
                    else:
                        mid = r["merchant_id"]
                        m_node = nodes.get(mid) if mid else None
                        c_agent = m_node["parent_id"] if m_node else r["agent_id"]
                        if ntype == "MERCHANT" and mid == org_id:
                            matched_rows.append(r)
                        elif ntype == "AGENT" and c_agent == org_id:
                            matched_rows.append(r)
            else:
                matched_rows = list(rows)

            totals_raw: dict[str, dict[str, Decimal]] = {}
            ccy_decimals: dict[str, int] = {}
            entries_out = []

            for r in matched_rows:
                ccy = r["currency"]
                dec = int(r["currency_decimals"])
                ccy_decimals[ccy] = dec
                t = totals_raw.setdefault(
                    ccy,
                    {
                        "merchant_delta": ZERO,
                        "platform_delta": ZERO,
                        "agent_delta": ZERO,
                        "rider_delta": ZERO,
                        "tax_delta": ZERO,
                        "customer_cash_delta": ZERO,
                    },
                )
                for field in t:
                    t[field] += to_decimal(r[field])

                entries_out.append(
                    {
                        "entry_id": r["entry_id"],
                        "order_id": r["order_id"],
                        "entry_type": r["entry_type"],
                        "period": r["period"],
                        "currency": ccy,
                        "store_id": r["store_id"],
                        "merchant_id": r["merchant_id"],
                        "agent_id": r["agent_id"],
                        "rider_id": r["rider_id"],
                        "merchant_delta": r["merchant_delta"],
                        "platform_delta": r["platform_delta"],
                        "agent_delta": r["agent_delta"],
                        "rider_delta": r["rider_delta"],
                        "tax_delta": r["tax_delta"],
                        "customer_cash_delta": r["customer_cash_delta"],
                        "occurred_at": r["occurred_at_raw"],
                        "recorded_at": r["recorded_at_raw"],
                        "explanation": r["explanation"],
                    }
                )

            totals_by_currency = {
                ccy: {k: fmt_money(v, ccy_decimals[ccy]) for k, v in vals.items()}
                for ccy, vals in sorted(totals_raw.items())
            }

            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": attr_mode,
                "entry_count": len(entries_out),
                "totals_by_currency": totals_by_currency,
                "entries": entries_out,
            }

    # -------------------- #27 骑手收入对账单查询 --------------------

    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict]:
        rider_id = (rider_id or "").strip()
        period = (query.get("period") or "").strip() or None
        ccy_filter = (query.get("currency") or "").strip().upper() or None
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            self.org_service.check_entity_access(conn, rider_id, as_of_ts=as_of_ts)

            clauses = ["rider_id = ?"]
            params: list[str] = [rider_id]
            if ccy_filter:
                clauses.append("currency = ?")
                params.append(ccy_filter)
            if period:
                clauses.append("period = ?")
                params.append(period)
            if as_of_ts is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_ts)

            rows = conn.execute(
                f"SELECT * FROM ledger_entries WHERE {' AND '.join(clauses)} ORDER BY seq ASC",
                params,
            ).fetchall()

            currency = ccy_filter
            if not currency:
                if rows:
                    currency = rows[0]["currency"]
                else:
                    r_prof = self.org_service.get_rider_profile_at(conn, rider_id, as_of_ts=as_of_ts)
                    if r_prof.get("country"):
                        r_row = conn.execute(
                            "SELECT settlement_currency FROM rules WHERE country = ? ORDER BY id DESC LIMIT 1",
                            (r_prof["country"],),
                        ).fetchone()
                        currency = r_row["settlement_currency"] if r_row else "EUR"
                    else:
                        currency = "EUR"

            decimals = self.rule_service.get_currency_decimals(conn, currency)
            total_earned = ZERO
            completed_orders: set[str] = set()
            cancelled_comp_orders: set[str] = set()

            for r in rows:
                if r["currency"] != currency:
                    continue
                if r["entry_type"] == "BANK_RETURN_FEE":
                    continue
                delta = to_decimal(r["rider_delta"])
                total_earned += delta
                if r["entry_type"] == "SETTLEMENT":
                    completed_orders.add(r["order_id"])
                elif r["entry_type"] == "CANCELLATION" and delta > ZERO:
                    cancelled_comp_orders.add(r["order_id"])

            bals = self.ledger_service.read_entity_balances(conn, rider_id, currency, as_of_ts=as_of_ts)

            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": currency,
                "pending_balance": fmt_money(bals["pending_balance"], decimals),
                "settled_balance": fmt_money(bals["settled_balance"], decimals),
                "total_earned": fmt_money(total_earned, decimals),
                "completed_orders_count": len(completed_orders),
                "cancelled_comp_count": len(cancelled_comp_orders),
            }

    # -------------------- #28 商家月度税务与发票预览单 --------------------

    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict]:
        merchant_id = (merchant_id or "").strip()
        period = (query.get("period") or "").strip()
        currency = (query.get("currency") or "").strip().upper()
        if not merchant_id or not period or not currency:
            raise ValidationError("merchant_id, period, currency are required")
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            self.org_service.check_entity_access(conn, merchant_id, as_of_ts=as_of_ts)
            decimals = self.rule_service.get_currency_decimals(conn, currency)

            le_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
            le_params: list[str] = [merchant_id, period, currency]
            if as_of_ts is not None:
                le_clauses.append("recorded_at <= ?")
                le_params.append(as_of_ts)

            le_rows = conn.execute(
                f"SELECT * FROM ledger_entries WHERE {' AND '.join(le_clauses)} ORDER BY seq ASC",
                le_params,
            ).fetchall()

            # 对 Round 1 历史分录缺少 tax_breakdown_delta_json 的情况，批量拉取 orders.tax_breakdown_json 兜底
            fallback_order_ids = [
                r["order_id"]
                for r in le_rows
                if r["entry_type"] in ("SETTLEMENT", "CANCELLATION")
                and (not r["tax_breakdown_delta_json"] or r["tax_breakdown_delta_json"] == "{}")
            ]
            fallback_tb: dict[str, dict] = {}
            if fallback_order_ids:
                ph = ",".join("?" for _ in fallback_order_ids)
                for o_r in conn.execute(
                    f"SELECT order_id, tax_breakdown_json FROM orders WHERE order_id IN ({ph})",
                    fallback_order_ids,
                ).fetchall():
                    fallback_tb[o_r["order_id"]] = json.loads(o_r["tax_breakdown_json"] or "{}")

            gross_cust_paid = ZERO
            total_order_tax = ZERO
            net_merchant_rev = ZERO
            tax_by_cat: dict[str, Decimal] = {}

            for r in le_rows:
                etype = r["entry_type"]
                if etype in ("VALUE_ADDED_FEE", "BANK_RETURN_FEE"):
                    # 增值服务费在发票预览中单独按 value_added_fees_ex_tax / value_added_tax 展示；退汇费非营业收入
                    continue
                if etype in ("SETTLEMENT", "CANCELLATION", "REFUND"):
                    gross_cust_paid += to_decimal(r["customer_cash_delta"])
                total_order_tax += to_decimal(r["tax_delta"])
                net_merchant_rev += to_decimal(r["merchant_delta"])

                tb_raw = json.loads(r["tax_breakdown_delta_json"] or "{}")
                if not tb_raw and etype in ("SETTLEMENT", "CANCELLATION"):
                    tb_raw = fallback_tb.get(r["order_id"], {})
                for cat, amt_str in tb_raw.items():
                    tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + to_decimal(amt_str)

            # 增值服务费明细
            vas_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
            vas_params: list[str] = [merchant_id, period, currency]
            if as_of_ts is not None:
                vas_clauses.append("recorded_at <= ?")
                vas_params.append(as_of_ts)

            vas_rows = conn.execute(
                f"SELECT amount_ex_tax, tax_amount FROM value_added_charges WHERE {' AND '.join(vas_clauses)}",
                vas_params,
            ).fetchall()
            vas_ex_tax = ZERO
            vas_tax = ZERO
            for vr in vas_rows:
                vas_ex_tax += to_decimal(vr["amount_ex_tax"])
                vas_tax += to_decimal(vr["tax_amount"])

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency,
                "gross_customer_paid": fmt_money(gross_cust_paid, decimals),
                "total_tax": fmt_money(total_order_tax, decimals),
                "tax_by_category": {cat: fmt_money(val, decimals) for cat, val in tax_by_cat.items()},
                "value_added_fees_ex_tax": fmt_money(vas_ex_tax, decimals),
                "value_added_tax": fmt_money(vas_tax, decimals),
                "net_merchant_revenue": fmt_money(net_merchant_rev, decimals),
            }
