# -*- coding: utf-8 -*-
"""Round 2 多视角审计报表与月度超额累进阶梯清算回补服务。"""
from __future__ import annotations

from decimal import Decimal
import json

import accounting as acct
from db import DatabaseManager
from money import (
    ApiError,
    fmt_money,
    now_iso,
    parse_decimal,
    period_of,
    quantize,
)
from org_service import OrgService, maybe_inject_mid_fault, norm_ts, norm_ts_or
from promo_service import PromoService, decimals_for_currency
from settle_math import cumulative_commission


class ReportService:
    def __init__(self, db: DatabaseManager, org: OrgService, promo: PromoService) -> None:
        self.db = db
        self.org = org
        self.promo = promo

    def _currency_decimals(self, conn, currency: str) -> int:
        return decimals_for_currency(conn, currency)

    # ------------------------------------------------------------------
    # #25 月度超额累进阶梯清算回补
    # ------------------------------------------------------------------
    def _choose_tiers(self, conn, merchant_id, country, period, rows, settled_at):
        distinct = set()
        for r in rows:
            tj = r["commission_tiers_json"]
            if tj:
                distinct.add(tj)
        if len(distinct) == 1:
            return json.loads(next(iter(distinct))) or []
        # 商家协议优先
        contract = conn.execute(
            "SELECT commission_tiers_json FROM contracts WHERE target_type='MERCHANT' "
            "AND target_id=? AND effective_from <= ? AND (effective_to IS NULL OR effective_to > ?) "
            "ORDER BY effective_from DESC, recorded_at DESC, id DESC LIMIT 1",
            (merchant_id, settled_at, settled_at),
        ).fetchone()
        if contract is not None and contract["commission_tiers_json"]:
            loaded = json.loads(contract["commission_tiers_json"] or "[]")
            if loaded:
                return loaded
        rule = conn.execute(
            "SELECT commission_tiers_json FROM rules WHERE country=? "
            "AND effective_from <= ? AND (effective_to IS NULL OR effective_to > ?) "
            "ORDER BY effective_from DESC, published_at DESC LIMIT 1",
            (country, settled_at, settled_at),
        ).fetchone()
        if rule is not None:
            return json.loads(rule["commission_tiers_json"] or "[]")
        return json.loads(next(iter(distinct))) if distinct else []

    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = str(payload.get("settlement_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        if not settlement_id or not country or not period:
            raise ApiError(400, "INVALID_BODY", "settlement_id, country, period are required")
        settled_at = norm_ts_or(payload.get("settled_at"), now_iso(), "settled_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), settled_at, "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM bracket_settlements WHERE settlement_id=?",
                (settlement_id,),
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            currencies_rows = conn.execute(
                "SELECT DISTINCT settlement_currency FROM orders WHERE country=? AND period=? "
                "AND status IN ('COMPLETED','CANCELLED')",
                (country, period),
            ).fetchall()
            adjustments = []
            for crow in currencies_rows:
                currency = crow["settlement_currency"]
                decimals = self._currency_decimals(conn, currency)
                rows = conn.execute(
                    "SELECT * FROM orders WHERE country=? AND period=? AND settlement_currency=? "
                    "AND status IN ('COMPLETED','CANCELLED')",
                    (country, period, currency),
                ).fetchall()
                by_merchant: dict[str, list] = {}
                for r in rows:
                    if r["merchant_id"]:
                        by_merchant.setdefault(r["merchant_id"], []).append(r)
                for merchant_id, mrows in by_merchant.items():
                    final_gmv = Decimal("0")
                    charged_p = Decimal("0")
                    charged_a = Decimal("0")
                    agent_id = None
                    for r in mrows:
                        if r["net_goods_amount"]:
                            final_gmv += parse_decimal(
                                r["net_goods_amount"], "net_goods_amount", allow_negative=True)
                        charged_p += parse_decimal(
                            r["commission_platform_current"] or "0",
                            "commission_platform_current", allow_negative=True)
                        charged_a += parse_decimal(
                            r["commission_agent_current"] or "0",
                            "commission_agent_current", allow_negative=True)
                        if r["agent_id"]:
                            agent_id = r["agent_id"]
                    if final_gmv < 0:
                        final_gmv = Decimal("0")
                    tiers = self._choose_tiers(
                        conn, merchant_id, country, period, mrows, settled_at)
                    target_p, target_a = cumulative_commission(final_gmv, tiers, decimals)
                    # 加上此前已做的月度清算调整
                    prior = conn.execute(
                        "SELECT delta_platform, delta_agent FROM bracket_adjustments "
                        "WHERE merchant_id=? AND country=? AND period=? AND currency=?",
                        (merchant_id, country, period, currency),
                    ).fetchall()
                    for p in prior:
                        charged_p += parse_decimal(
                            p["delta_platform"], "delta_platform", allow_negative=True)
                        charged_a += parse_decimal(
                            p["delta_agent"], "delta_agent", allow_negative=True)
                    delta_p = quantize(target_p - charged_p, decimals)
                    delta_a = quantize(target_a - charged_a, decimals)
                    delta_m = quantize(-(delta_p + delta_a), decimals)
                    if delta_p == 0 and delta_a == 0 and delta_m == 0:
                        continue
                    acct.apply_signed_settled(
                        conn, merchant_id, currency, decimals, delta_m,
                        event_type="ADJUSTMENT", order_id="",
                        occurred_at=settled_at, recorded_at=recorded_at,
                    )
                    acct.apply_signed_settled(
                        conn, acct.PLATFORM_ENTITY, currency, decimals, delta_p,
                        event_type="ADJUSTMENT", order_id="",
                        occurred_at=settled_at, recorded_at=recorded_at,
                    )
                    if agent_id and delta_a != 0:
                        acct.apply_signed_settled(
                            conn, agent_id, currency, decimals, delta_a,
                            event_type="ADJUSTMENT", order_id="",
                            occurred_at=settled_at, recorded_at=recorded_at,
                        )
                    acct.insert_ledger_entry(
                        conn, order_id="", entry_type="ADJUSTMENT", country=country,
                        currency=currency,
                        decimals=decimals, merchant_id=merchant_id, agent_id=agent_id,
                        merchant_delta=delta_m, platform_delta=delta_p, agent_delta=delta_a,
                        occurred_at=settled_at, recorded_at=recorded_at,
                        explanation="Monthly progressive bracket settlement adjustment",
                        source_type="BRACKET", source_id=settlement_id, period=period,
                    )
                    conn.execute(
                        "INSERT INTO bracket_adjustments(settlement_id,merchant_id,country,"
                        "period,currency,delta_merchant,delta_platform,delta_agent,recorded_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (settlement_id, merchant_id, country, period, currency,
                         fmt_money(delta_m, decimals), fmt_money(delta_p, decimals),
                         fmt_money(delta_a, decimals), recorded_at),
                    )
                    maybe_inject_mid_fault()
                    adjustments.append({
                        "merchant_id": merchant_id,
                        "currency": currency,
                        "delta_merchant_net": fmt_money(delta_m, decimals),
                        "delta_platform_net": fmt_money(delta_p, decimals),
                        "delta_agent_net": fmt_money(delta_a, decimals),
                    })
            response = {
                "ok": True,
                "settlement_id": settlement_id,
                "period": period,
                "adjusted_merchants_count": len(adjustments),
                "adjustments": adjustments,
            }
            conn.execute(
                "INSERT INTO bracket_settlements(settlement_id,country,period,settled_at,"
                "recorded_at,response_json) VALUES (?,?,?,?,?,?)",
                (settlement_id, country, period, settled_at, recorded_at,
                 json.dumps(response, ensure_ascii=False)),
            )
            return 200, response

    # ------------------------------------------------------------------
    # #26 组织视角账本汇总
    # ------------------------------------------------------------------
    def get_org_ledger(self, org_id: str, query: dict[str, str],
                       actor_id: str | None) -> tuple[int, dict]:
        period = query.get("period")
        if period is not None:
            period = str(period).strip() or None
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        mode = str(query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        if mode not in ("OCCURRENCE", "CURRENT"):
            raise ApiError(400, "INVALID_QUERY", "attribution_mode must be OCCURRENCE or CURRENT")
        with self.db.transaction(immediate=False) as conn:
            org = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id=?", (org_id,)
            ).fetchone()
            if org is None:
                raise ApiError(404, "NOT_FOUND", f"org {org_id} not found")
            if not self.org.is_ancestor_or_self(conn, actor_id, org_id):
                raise ApiError(403, "FORBIDDEN")
            sql = "SELECT * FROM ledger_entries WHERE 1=1"
            params: list = []
            if period:
                sql += " AND period=?"
                params.append(period)
            if as_of_norm:
                sql += " AND recorded_at <= ?"
                params.append(as_of_norm)
            sql += " ORDER BY entry_id ASC"
            all_rows = conn.execute(sql, params).fetchall()

            if mode == "OCCURRENCE":
                node_type = org["node_type"]
                def match(r) -> bool:
                    if node_type == "HQ":
                        return True
                    if node_type == "STORE":
                        return r["store_id"] == org_id
                    if node_type == "MERCHANT":
                        return r["merchant_id"] == org_id
                    if node_type == "AGENT":
                        return r["agent_id"] == org_id
                    return False
            else:
                # 计算当前组织子树
                nodes = conn.execute("SELECT node_id,node_type,parent_id FROM org_nodes").fetchall()
                children: dict[str | None, list] = {}
                for n in nodes:
                    children.setdefault(n["parent_id"], []).append(n)
                subtree_ids = set()
                stack = [org_id]
                while stack:
                    cur = stack.pop()
                    if cur in subtree_ids:
                        continue
                    subtree_ids.add(cur)
                    for c in children.get(cur, []):
                        stack.append(c["node_id"])
                store_ids = {n["node_id"] for n in nodes
                             if n["node_type"] == "STORE" and n["node_id"] in subtree_ids}
                merchant_ids = {n["node_id"] for n in nodes
                                if n["node_type"] == "MERCHANT" and n["node_id"] in subtree_ids}
                agent_ids = {n["node_id"] for n in nodes
                             if n["node_type"] == "AGENT" and n["node_id"] in subtree_ids}

                def match(r) -> bool:
                    if org["node_type"] == "HQ":
                        return True
                    return (
                        (r["store_id"] in store_ids)
                        or (r["merchant_id"] in merchant_ids)
                        or (r["agent_id"] in agent_ids)
                    )

            matched = [r for r in all_rows if match(r)]
            totals: dict[str, dict[str, Decimal]] = {}
            dec_by_cur: dict[str, int] = {}
            entries = []
            fields = (
                ("merchant_delta", "merchant_id"),
                ("platform_delta", None),
                ("agent_delta", None),
                ("rider_delta", None),
                ("tax_delta", None),
                ("customer_cash_delta", None),
            )
            for r in matched:
                cur = r["currency"]
                if cur not in totals:
                    totals[cur] = {k: Decimal("0") for k, _ in fields}
                    dec_by_cur[cur] = self._currency_decimals(conn, cur)
                for k, _ in fields:
                    totals[cur][k] += parse_decimal(r[k], k, allow_negative=True)
                entries.append({
                    "entry_id": f"LE_{int(r['entry_id']):04d}",
                    "order_id": r["order_id"] or None,
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": cur,
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "store_id": r["store_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "explanation": r["explanation"],
                })
            totals_fmt = {}
            for cur, vals in totals.items():
                dec = dec_by_cur[cur]
                totals_fmt[cur] = {k: fmt_money(v, dec) for k, v in vals.items()}
            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": mode,
                "entry_count": len(entries),
                "totals_by_currency": totals_fmt,
                "entries": entries,
            }

    # ------------------------------------------------------------------
    # #27 骑手收入对账单
    # ------------------------------------------------------------------
    def rider_statement(self, rider_id: str, query: dict[str, str],
                        actor_id: str | None) -> tuple[int, dict]:
        currency = str(query.get("currency") or "").strip().upper()
        period = query.get("period")
        if period is not None:
            period = str(period).strip() or None
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            rider = conn.execute(
                "SELECT * FROM riders WHERE rider_id=?", (rider_id,)
            ).fetchone()
            has_version = conn.execute(
                "SELECT 1 FROM rider_versions WHERE rider_id=? LIMIT 1", (rider_id,)
            ).fetchone()
            if rider is None and has_version is None:
                raise ApiError(404, "NOT_FOUND", f"rider {rider_id} not found")
            if not self.org.can_access_entity(conn, actor_id, rider_id):
                raise ApiError(403, "FORBIDDEN")
            if not currency:
                acc = conn.execute(
                    "SELECT currency FROM accounts WHERE entity_id=? ORDER BY currency LIMIT 1",
                    (rider_id,),
                ).fetchone()
                if acc is not None:
                    currency = acc["currency"]
                elif rider is not None and rider["country"]:
                    rr = conn.execute(
                        "SELECT settlement_currency FROM rules WHERE country=? "
                        "ORDER BY effective_from DESC LIMIT 1",
                        (rider["country"],),
                    ).fetchone()
                    currency = rr["settlement_currency"] if rr is not None else "EUR"
                else:
                    currency = "EUR"
            decimals = self._currency_decimals(conn, currency)
            if as_of_norm is None:
                vals = acct.get_account_values(conn, rider_id, currency)
                pending = vals["pending_balance"]
                settled = vals["settled_balance"]
            else:
                evs = conn.execute(
                    "SELECT pending_delta, settled_delta FROM account_events "
                    "WHERE entity_id=? AND currency=? AND recorded_at <= ?",
                    (rider_id, currency, as_of_norm),
                ).fetchall()
                pending = Decimal("0")
                settled = Decimal("0")
                for e in evs:
                    pending += parse_decimal(e["pending_delta"], "pending_delta", allow_negative=True)
                    settled += parse_decimal(e["settled_delta"], "settled_delta", allow_negative=True)
                pending = quantize(pending, decimals)
                settled = quantize(settled, decimals)
            # 累计骑手收入（含结算/退款/补贴调整）
            lsql = ("SELECT rider_delta, period FROM ledger_entries WHERE rider_id=? "
                    "AND currency=?")
            lparams: list = [rider_id, currency]
            if period:
                lsql += " AND period=?"
                lparams.append(period)
            if as_of_norm:
                lsql += " AND recorded_at <= ?"
                lparams.append(as_of_norm)
            total_earned = Decimal("0")
            for r in conn.execute(lsql, lparams).fetchall():
                total_earned += parse_decimal(r["rider_delta"], "rider_delta", allow_negative=True)
            total_earned = quantize(total_earned, decimals)
            osql = ("SELECT * FROM orders WHERE rider_id=? AND settlement_currency=?")
            oparams: list = [rider_id, currency]
            if period:
                osql += " AND period=?"
                oparams.append(period)
            if as_of_norm:
                osql += " AND COALESCE(completed_recorded_at, cancelled_recorded_at, business_at) <= ?"
                oparams.append(as_of_norm)
            o_rows = conn.execute(osql, oparams).fetchall()
            completed_count = 0
            cancelled_comp = 0
            for o in o_rows:
                if o["status"] == "COMPLETED":
                    completed_count += 1
                elif o["status"] == "CANCELLED":
                    try:
                        splits = json.loads(o["splits_json"] or "{}")
                        rn = parse_decimal(splits.get("rider_net", "0"), "rider_net",
                                           allow_negative=True)
                        if rn != 0:
                            cancelled_comp += 1
                    except Exception:
                        pass
            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": currency,
                "pending_balance": fmt_money(pending, decimals),
                "settled_balance": fmt_money(settled, decimals),
                "total_earned": fmt_money(total_earned, decimals),
                "completed_orders_count": completed_count,
                "cancelled_comp_count": cancelled_comp,
            }

    # ------------------------------------------------------------------
    # #28 商家月度税务与发票预览单
    # ------------------------------------------------------------------
    def invoice_preview(self, merchant_id: str, query: dict[str, str],
                        actor_id: str | None) -> tuple[int, dict]:
        period = query.get("period")
        if period is not None:
            period = str(period).strip() or None
        currency = str(query.get("currency") or "").strip().upper()
        as_of_raw = query.get("as_of")
        as_of_norm = norm_ts(as_of_raw, "as_of") if as_of_raw else None
        with self.db.transaction(immediate=False) as conn:
            merchant = conn.execute(
                "SELECT * FROM org_nodes WHERE node_id=?", (merchant_id,)
            ).fetchone()
            if merchant is None:
                raise ApiError(404, "NOT_FOUND", f"merchant {merchant_id} not found")
            if not self.org.is_ancestor_or_self(conn, actor_id, merchant_id):
                raise ApiError(403, "FORBIDDEN")
            if not currency:
                row0 = conn.execute(
                    "SELECT settlement_currency FROM orders WHERE merchant_id=? "
                    "ORDER BY recorded_at DESC LIMIT 1",
                    (merchant_id,),
                ).fetchone()
                currency = row0["settlement_currency"] if row0 is not None else "EUR"
            decimals = self._currency_decimals(conn, currency)
            sql = ("SELECT * FROM orders WHERE merchant_id=? AND settlement_currency=? "
                   "AND status IN ('COMPLETED','CANCELLED')")
            params: list = [merchant_id, currency]
            if period:
                sql += " AND period=?"
                params.append(period)
            if as_of_norm:
                sql += (" AND COALESCE(completed_recorded_at, cancelled_recorded_at, "
                        "recorded_at) <= ?")
                params.append(as_of_norm)
            rows = conn.execute(sql, params).fetchall()
            gross_customer = Decimal("0")
            total_tax = Decimal("0")
            tax_by_cat: dict[str, Decimal] = {}
            net_merchant = Decimal("0")
            for o in rows:
                if as_of_norm is None:
                    splits = json.loads(o["splits_json"] or "{}")
                    breakdown = json.loads(o["tax_breakdown_json"] or "{}")
                    cust = parse_decimal(splits.get("customer_paid", "0"), "customer_paid", allow_negative=True)
                    tax_amt = parse_decimal(splits.get("tax_amount", "0"), "tax_amount", allow_negative=True)
                    merch = parse_decimal(splits.get("merchant_net", "0"), "merchant_net", allow_negative=True)
                else:
                    initial_splits = json.loads(o["initial_splits_json"] or o["splits_json"] or "{}")
                    initial_breakdown = json.loads(
                        o["tax_breakdown_initial_json"] or o["tax_breakdown_json"] or "{}")
                    cust = parse_decimal(initial_splits.get("customer_paid", "0"), "customer_paid", allow_negative=True)
                    tax_amt = parse_decimal(initial_splits.get("tax_amount", "0"), "tax_amount", allow_negative=True)
                    merch = parse_decimal(initial_splits.get("merchant_net", "0"), "merchant_net", allow_negative=True)
                    breakdown = dict(initial_breakdown)
                    refunds = conn.execute(
                        "SELECT * FROM refunds WHERE order_id=? AND status='APPLIED' "
                        "AND recorded_at <= ? ORDER BY id ASC",
                        (o["order_id"], as_of_norm),
                    ).fetchall()
                    for rf in refunds:
                        cust -= parse_decimal(rf["total_refund_to_customer"],
                                              "total_refund_to_customer", allow_negative=True)
                        deltas = json.loads(rf["deltas_json"] or "{}")
                        merch += parse_decimal(deltas.get("merchant", "0"), "merchant", allow_negative=True)
                        tax_amt += parse_decimal(deltas.get("tax", "0"), "tax", allow_negative=True)
                        tdelta = json.loads(rf["tax_breakdown_delta_json"] or "{}")
                        for cat, dv in tdelta.items():
                            old = parse_decimal(breakdown.get(cat, "0"), cat, allow_negative=True)
                            breakdown[cat] = str(old + parse_decimal(dv, cat, allow_negative=True))
                gross_customer += cust
                total_tax += tax_amt
                net_merchant += merch
                for cat, val in breakdown.items():
                    tax_by_cat[cat] = tax_by_cat.get(cat, Decimal("0")) + parse_decimal(
                        val, cat, allow_negative=True)
            # 增值服务费
            vas_sql = "SELECT * FROM value_added_charges WHERE merchant_id=? AND currency=?"
            vas_params: list = [merchant_id, currency]
            if as_of_norm:
                vas_sql += " AND recorded_at <= ?"
                vas_params.append(as_of_norm)
            vas_rows = conn.execute(vas_sql, vas_params).fetchall()
            vas_ex = Decimal("0")
            vas_tax = Decimal("0")
            for v in vas_rows:
                if period and period_of(v["occurred_at"]) != period:
                    continue
                vas_ex += parse_decimal(v["amount_ex_tax"], "amount_ex_tax", allow_negative=True)
                vas_tax += parse_decimal(v["tax_amount"], "tax_amount", allow_negative=True)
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
