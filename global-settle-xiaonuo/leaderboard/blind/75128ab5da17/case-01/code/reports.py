# -*- coding: utf-8 -*-
"""月度超额累进阶梯清算回补、组织账本汇总、骑手对账单与商家税务发票预览。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import check_stage_fault, get_actor_id
from ledger import LedgerService, _apply_balance_state
from money import ZERO, allocate_proportional, fmt_amount, quantize_amount
from orgs import OrgService
from rules import RuleService
from time_utils import now_utc_iso, to_utc_key


class ReportService:
    def __init__(self, orgs: OrgService, rules: RuleService, ledger: LedgerService) -> None:
        self.orgs = orgs
        self.rules = rules
        self.ledger = ledger

    def settle_period_brackets(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        settlement_id = str(payload.get("settlement_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        settled_at = str(payload.get("settled_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not settlement_id or not country or not period:
            return 400, {"ok": False, "error": "INVALID_PERIOD_SETTLEMENT_PAYLOAD"}

        try:
            settled_utc = to_utc_key(settled_at)
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT response_json FROM period_bracket_settlements WHERE settlement_id = ?",
            (settlement_id,),
        ).fetchone()
        if existing:
            return 200, json.loads(existing["response_json"])

        orders = conn.execute(
            """
            SELECT * FROM orders
            WHERE country = ?
              AND status = 'COMPLETED'
              AND substr(occurred_at_utc, 1, 7) = ?
              AND merchant_id_at_occ IS NOT NULL
            ORDER BY occurred_at_utc ASC, order_id ASC
            """,
            (country, period),
        ).fetchall()

        by_merchant: dict[str, list[sqlite3.Row]] = {}
        for o in orders:
            by_merchant.setdefault(o["merchant_id_at_occ"], []).append(o)

        adjustments: list[dict] = []
        for merchant_id in sorted(by_merchant.keys()):
            m_orders = by_merchant[merchant_id]
            last_ord = m_orders[-1]
            ccy = last_ord["settlement_currency"]
            decimals = self.rules.get_currency_decimals(conn, ccy)

            _, tiers, _ = self.rules.resolve_effective_terms(
                conn,
                country,
                last_ord["store_id"],
                merchant_id,
                last_ord["ordered_at_utc"],
                last_ord["occurred_at_utc"],
            )

            net_gmv = ZERO
            booked_plat = ZERO
            booked_agent = ZERO

            for ord_row in m_orders:
                oid = ord_row["order_id"]
                splits = json.loads(ord_row["splits_json"])
                fx = Decimal(ord_row["fx_rate_used"]) if ord_row["fx_rate_used"] else Decimal("1")

                orig_gmv = (
                    Decimal(ord_row["commission_base_gmv"])
                    if ord_row["commission_base_gmv"] is not None
                    else Decimal(ord_row["goods_net"] or "0")
                )

                if ord_row["commission_charged_platform"] is not None:
                    c_plat = Decimal(ord_row["commission_charged_platform"])
                else:
                    # 兼容 Round 1 老订单：剥离配送收支差额得出原抽成
                    dp = json.loads(ord_row["delivery_pricing_json"])
                    cust_deliv = quantize_amount(Decimal(dp["customer_delivery_fee"]) * fx, decimals)
                    c_plat = Decimal(splits["platform_net"]) - (cust_deliv - Decimal(splits["rider_net"]))

                if ord_row["commission_charged_agent"] is not None:
                    c_agent = Decimal(ord_row["commission_charged_agent"])
                else:
                    c_agent = Decimal(splits["agent_net"])

                ref_rows = conn.execute(
                    """
                    SELECT comm_base_reversed, comm_plat_reversed, comm_agent_reversed
                    FROM order_refunds
                    WHERE order_id = ? AND status = 'APPLIED'
                    """,
                    (oid,),
                ).fetchall()
                rev_gmv = sum((Decimal(r["comm_base_reversed"]) for r in ref_rows), ZERO)
                rev_plat = sum((Decimal(r["comm_plat_reversed"]) for r in ref_rows), ZERO)
                rev_agent = sum((Decimal(r["comm_agent_reversed"]) for r in ref_rows), ZERO)

                net_gmv += max(ZERO, orig_gmv - rev_gmv)
                booked_plat += c_plat - rev_plat
                booked_agent += c_agent - rev_agent

            # 扣除同账期已发生过的 ADJUSTMENT 分录（含因关账顺延至其他会计期的该期清算调整）
            prior_adj_rows = conn.execute(
                """
                SELECT platform_delta, agent_delta
                FROM ledger_entries
                WHERE order_id = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
                """,
                (f"BRK_{period}_{merchant_id}", ccy),
            ).fetchall()
            booked_plat += sum((Decimal(r["platform_delta"]) for r in prior_adj_rows), ZERO)
            booked_agent += sum((Decimal(r["agent_delta"]) for r in prior_adj_rows), ZERO)

            exp_plat_raw, exp_agent_raw = self.rules.compute_cumulative_commission(tiers, net_gmv)
            exp_plat = quantize_amount(exp_plat_raw, decimals)
            exp_agent = quantize_amount(exp_agent_raw, decimals)

            delta_plat = quantize_amount(exp_plat - booked_plat, decimals)
            delta_agent = quantize_amount(exp_agent - booked_agent, decimals)
            delta_merch = quantize_amount(-(delta_plat + delta_agent), decimals)

            if delta_plat == ZERO and delta_agent == ZERO and delta_merch == ZERO:
                continue

            agent_id = last_ord["agent_id_at_occ"]
            self.ledger.record_ledger_entry(
                conn,
                order_id=f"BRK_{period}_{merchant_id}",
                entry_type="ADJUSTMENT",
                country=country,
                currency=ccy,
                decimals=decimals,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=delta_merch,
                platform_delta=delta_plat,
                agent_delta=delta_agent,
                rider_delta=quantize_amount(ZERO, decimals),
                tax_delta=quantize_amount(ZERO, decimals),
                customer_cash_delta=quantize_amount(ZERO, decimals),
                occurred_at=settled_at,
                recorded_at=recorded_at,
                explanation=f"Period {period} progressive bracket clawback/adjustment",
                meta={"settlement_id": settlement_id, "net_gmv": str(net_gmv)},
            )

            check_stage_fault("FAIL_MID_SETTLEMENT")

            for eid, amt in ((merchant_id, delta_merch), (agent_id, delta_agent), ("PLATFORM", delta_plat)):
                if eid and amt != ZERO:
                    self.ledger.post_movement(
                        conn,
                        entity_id=eid,
                        currency=ccy,
                        decimals=decimals,
                        movement_type="BRACKET_ADJUSTMENT",
                        settled_delta=amt,
                        ref_type="PERIOD_BRACKET",
                        ref_id=f"{settlement_id}:{merchant_id}",
                        occurred_at=settled_at,
                        recorded_at=recorded_at,
                    )

            adjustments.append(
                {
                    "merchant_id": merchant_id,
                    "currency": ccy,
                    "delta_merchant_net": fmt_amount(delta_merch, decimals),
                    "delta_platform_net": fmt_amount(delta_plat, decimals),
                    "delta_agent_net": fmt_amount(delta_agent, decimals),
                }
            )

        resp = {
            "ok": True,
            "settlement_id": settlement_id,
            "period": period,
            "adjusted_merchants_count": len(adjustments),
            "adjustments": adjustments,
        }
        conn.execute(
            """
            INSERT INTO period_bracket_settlements(
                settlement_id, country, period, response_json,
                settled_at, settled_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                settlement_id,
                country,
                period,
                json.dumps(resp, ensure_ascii=False),
                settled_at,
                settled_utc,
                recorded_at,
                rec_utc,
            ),
        )
        return 200, resp

    def get_org_ledger(
        self, conn: sqlite3.Connection, org_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        period = (query.get("period") or "").strip() or None
        as_of = query.get("as_of")
        attribution_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        if attribution_mode not in {"OCCURRENCE", "CURRENT"}:
            return 400, {"ok": False, "error": "INVALID_ATTRIBUTION_MODE"}

        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        nodes = self.orgs.load_org_snapshot(conn, as_of_utc=as_of_utc)
        target = nodes.get(org_id)
        if not target:
            return 404, {"ok": False, "error": "ORG_NOT_FOUND"}

        actor_id = get_actor_id()
        if not self.orgs.is_actor_authorized_for_node(nodes, actor_id, org_id):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        children_map = self.orgs.build_children_map(nodes)
        subtree_ids = {org_id} | self.orgs.collect_descendants(children_map, org_id)
        is_hq = org_id == "HQ" or target["node_type"] == "HQ"

        clauses: list[str] = []
        params: list[str] = []
        if period:
            clauses.append("le.period = ?")
            params.append(period)
        if as_of_utc:
            clauses.append("le.recorded_at_utc <= ?")
            params.append(as_of_utc)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        rows = conn.execute(
            f"""
            SELECT le.*, o.store_id AS order_store_id
            FROM ledger_entries le
            LEFT JOIN orders o ON o.order_id = le.order_id
            {where_sql}
            ORDER BY le.seq ASC
            """,
            params,
        ).fetchall()

        # 缓存 CURRENT 模式下门店所属祖先
        store_ancestor_cache: dict[str, tuple[str | None, str | None]] = {}

        def resolve_current(nid: str | None) -> set[str]:
            if not nid or nid not in nodes:
                return set()
            anc = {nid}
            cur = nodes[nid]
            while cur.get("parent_id") and cur["parent_id"] not in anc:
                pid = cur["parent_id"]
                anc.add(pid)
                if pid not in nodes:
                    break
                cur = nodes[pid]
            return anc

        matched_entries: list[dict] = []
        sums_by_ccy: dict[str, dict[str, Decimal]] = {}

        for r in rows:
            include = False
            if is_hq:
                include = True
            elif attribution_mode == "OCCURRENCE":
                if (
                    r["merchant_id"] in subtree_ids
                    or r["agent_id"] in subtree_ids
                    or r["order_store_id"] in subtree_ids
                ):
                    include = True
            else:
                store_id = r["order_store_id"]
                if store_id:
                    if store_id in subtree_ids:
                        include = True
                    else:
                        if store_id not in store_ancestor_cache:
                            store_ancestor_cache[store_id] = self.orgs.resolve_store_ancestors(
                                conn, store_id, as_of_utc=as_of_utc
                            )
                        cur_m, cur_a = store_ancestor_cache[store_id]
                        if cur_m in subtree_ids or cur_a in subtree_ids:
                            include = True
                else:
                    if r["merchant_id"] and (resolve_current(r["merchant_id"]) & subtree_ids):
                        include = True
                    elif r["agent_id"] and (resolve_current(r["agent_id"]) & subtree_ids):
                        include = True

            if not include:
                continue

            ccy = r["currency"]
            bucket = sums_by_ccy.setdefault(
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
            bucket["merchant_delta"] += Decimal(r["merchant_delta"])
            bucket["platform_delta"] += Decimal(r["platform_delta"])
            bucket["agent_delta"] += Decimal(r["agent_delta"])
            bucket["rider_delta"] += Decimal(r["rider_delta"])
            bucket["tax_delta"] += Decimal(r["tax_delta"])
            bucket["customer_cash_delta"] += Decimal(r["customer_cash_delta"])

            matched_entries.append(
                {
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": ccy,
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "merchant_delta": r["merchant_delta"],
                    "platform_delta": r["platform_delta"],
                    "agent_delta": r["agent_delta"],
                    "rider_delta": r["rider_delta"],
                    "tax_delta": r["tax_delta"],
                    "customer_cash_delta": r["customer_cash_delta"],
                    "occurred_at": r["occurred_at"],
                    "recorded_at": r["recorded_at"],
                    "explanation": r["explanation"],
                }
            )

        totals_out: dict[str, dict[str, str]] = {}
        for ccy, b in sums_by_ccy.items():
            dec = self.rules.get_currency_decimals(conn, ccy)
            totals_out[ccy] = {k: fmt_amount(v, dec) for k, v in b.items()}

        return 200, {
            "ok": True,
            "org_id": org_id,
            "attribution_mode": attribution_mode,
            "entry_count": len(matched_entries),
            "totals_by_currency": totals_out,
            "entries": matched_entries,
        }

    def get_rider_statement(
        self, conn: sqlite3.Connection, rider_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        if not self.orgs.authorize_entity_access(conn, rider_id):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        period = (query.get("period") or "").strip() or None
        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        currency = (query.get("currency") or "").strip().upper()
        if not currency:
            currency = self.ledger._infer_entity_currency(conn, rider_id)
        decimals = self.rules.get_currency_decimals(conn, currency)

        _, bal = self.ledger.get_account_balance(
            conn, rider_id, {"currency": currency, **({"as_of": as_of} if as_of else {})}
        )

        clauses = ["rider_id = ?", "currency = ?"]
        params: list[str] = [rider_id, currency]
        if period:
            clauses.append("period = ?")
            params.append(period)
        if as_of_utc:
            clauses.append("recorded_at_utc <= ?")
            params.append(as_of_utc)

        rows = conn.execute(
            f"""
            SELECT order_id, entry_type, rider_delta
            FROM ledger_entries
            WHERE {' AND '.join(clauses)}
            ORDER BY seq ASC
            """,
            params,
        ).fetchall()

        total_earned = ZERO
        completed_orders: set[str] = set()
        cancelled_comp_orders: set[str] = set()

        for r in rows:
            rd = Decimal(r["rider_delta"])
            total_earned += rd
            if r["entry_type"] == "SETTLEMENT":
                completed_orders.add(r["order_id"])
            elif r["entry_type"] == "CANCEL_SETTLEMENT" and rd > ZERO:
                cancelled_comp_orders.add(r["order_id"])

        return 200, {
            "ok": True,
            "rider_id": rider_id,
            "currency": currency,
            "pending_balance": bal["pending_balance"],
            "settled_balance": bal["settled_balance"],
            "total_earned": fmt_amount(total_earned, decimals),
            "completed_orders_count": len(completed_orders),
            "cancelled_comp_count": len(cancelled_comp_orders),
        }

    def get_merchant_invoice_preview(
        self, conn: sqlite3.Connection, merchant_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        if not self.orgs.authorize_entity_access(conn, merchant_id):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        period = (query.get("period") or "").strip()
        if not period:
            return 400, {"ok": False, "error": "MISSING_PERIOD"}
        currency = (query.get("currency") or "").strip().upper()
        if not currency:
            currency = self.ledger._infer_entity_currency(conn, merchant_id)
        decimals = self.rules.get_currency_decimals(conn, currency)

        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        le_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
        le_params: list[str] = [merchant_id, period, currency]
        if as_of_utc:
            le_clauses.append("recorded_at_utc <= ?")
            le_params.append(as_of_utc)

        le_rows = conn.execute(
            f"SELECT * FROM ledger_entries WHERE {' AND '.join(le_clauses)} ORDER BY seq ASC",
            le_params,
        ).fetchall()

        gross_customer_paid = ZERO
        total_tax = ZERO
        net_merchant_revenue = ZERO
        order_ids_seen: set[str] = set()
        refund_tax_by_order: dict[str, Decimal] = {}

        for r in le_rows:
            etype = r["entry_type"]
            if etype in {"SETTLEMENT", "CANCEL_SETTLEMENT", "ORDER_REFUND"}:
                gross_customer_paid += Decimal(r["customer_cash_delta"])
                total_tax += Decimal(r["tax_delta"])
                net_merchant_revenue += Decimal(r["merchant_delta"])
                if etype in {"SETTLEMENT", "CANCEL_SETTLEMENT"}:
                    order_ids_seen.add(r["order_id"])
                elif etype == "ORDER_REFUND":
                    refund_tax_by_order[r["order_id"]] = (
                        refund_tax_by_order.get(r["order_id"], ZERO) + Decimal(r["tax_delta"])
                    )
            elif etype == "ADJUSTMENT":
                net_merchant_revenue += Decimal(r["merchant_delta"])

        tax_by_cat: dict[str, Decimal] = {}
        if order_ids_seen:
            placeholders = ",".join("?" for _ in order_ids_seen)
            ord_rows = conn.execute(
                f"SELECT order_id, tax_amount, tax_breakdown_json FROM orders WHERE order_id IN ({placeholders})",
                list(order_ids_seen),
            ).fetchall()
            for o in ord_rows:
                tb = json.loads(o["tax_breakdown_json"]) if o["tax_breakdown_json"] else {}
                if not tb:
                    continue
                ref_tax = refund_tax_by_order.get(o["order_id"], ZERO)  # negative or zero
                orig_tax = Decimal(o["tax_amount"] or "0")
                if ref_tax == ZERO or orig_tax == ZERO:
                    for cat, val_str in tb.items():
                        tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + Decimal(val_str)
                else:
                    # 按剩余税额比例缩放各品类税额（保证合计等于 orig_tax + ref_tax）
                    rem_tax = max(ZERO, orig_tax + ref_tax)
                    cats = list(tb.keys())
                    weights = [Decimal(tb[c]) for c in cats]
                    scaled = allocate_proportional(rem_tax, weights, decimals)
                    for cat, val in zip(cats, scaled):
                        tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + val

        vas_clauses = ["merchant_id = ?", "period = ?", "currency = ?"]
        vas_params: list[str] = [merchant_id, period, currency]
        if as_of_utc:
            vas_clauses.append("recorded_at_utc <= ?")
            vas_params.append(as_of_utc)
        vas_rows = conn.execute(
            f"SELECT amount_ex_tax, tax_amount FROM value_added_charges WHERE {' AND '.join(vas_clauses)}",
            vas_params,
        ).fetchall()
        vas_ex_tax = sum((Decimal(v["amount_ex_tax"]) for v in vas_rows), ZERO)
        vas_tax = sum((Decimal(v["tax_amount"]) for v in vas_rows), ZERO)

        return 200, {
            "ok": True,
            "merchant_id": merchant_id,
            "period": period,
            "currency": currency,
            "gross_customer_paid": fmt_amount(gross_customer_paid, decimals),
            "total_tax": fmt_amount(total_tax, decimals),
            "tax_by_category": {
                cat: fmt_amount(val, decimals) for cat, val in sorted(tax_by_cat.items())
            },
            "value_added_fees_ex_tax": fmt_amount(vas_ex_tax, decimals),
            "value_added_tax": fmt_amount(vas_tax, decimals),
            "net_merchant_revenue": fmt_amount(net_merchant_revenue, decimals),
        }

    # -------------------- Round 3 封账、返点重算与全量审计快照 (#35–#38) --------------------
    def close_period(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        closed_at = str(payload.get("closed_at") or now_utc_iso()).strip()

        if not country or not period:
            return 400, {"ok": False, "error": "INVALID_PERIOD_CLOSE_PAYLOAD"}

        try:
            closed_utc = to_utc_key(closed_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?",
            (country, period),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "country": country,
                "period": period,
                "closed": True,
                "entry_count": int(existing["entry_count"]),
            }

        rows = conn.execute(
            """
            SELECT le.*, o.country AS ord_country
            FROM ledger_entries le
            LEFT JOIN orders o ON o.order_id = le.order_id
            WHERE le.period = ?
            ORDER BY le.seq ASC
            """,
            (period,),
        ).fetchall()

        period_entries: list[sqlite3.Row] = []
        for r in rows:
            c = r["country"] or r["ord_country"] or self.ledger.infer_country(
                conn, order_id=r["order_id"], merchant_id=r["merchant_id"], entity_id=r["rider_id"], currency=r["currency"]
            )
            if c.upper() == country:
                period_entries.append(r)

        # 关账前核验期间内所有总账分录五方守恒
        for r in period_entries:
            dec = self.rules.get_currency_decimals(conn, r["currency"])
            five_sum = (
                Decimal(r["merchant_delta"])
                + Decimal(r["platform_delta"])
                + Decimal(r["agent_delta"])
                + Decimal(r["rider_delta"])
                + Decimal(r["tax_delta"])
            )
            if quantize_amount(five_sum, dec) != quantize_amount(Decimal(r["customer_cash_delta"]), dec):
                return 409, {
                    "ok": False,
                    "error": "PERIOD_LEDGER_UNBALANCED",
                    "entry_id": r["entry_id"],
                }

        conn.execute(
            """
            INSERT INTO closed_periods(country, period, closed_at, closed_at_utc, entry_count)
            VALUES (?, ?, ?, ?, ?)
            """,
            (country, period, closed_at, closed_utc, len(period_entries)),
        )
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": len(period_entries),
        }

    def get_periods_status(self, conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
        country = (query.get("country") or "").strip().upper()
        if not country:
            return 400, {"ok": False, "error": "MISSING_COUNTRY"}

        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        cp_clauses = ["country = ?"]
        cp_params: list[str] = [country]
        if as_of_utc:
            cp_clauses.append("closed_at_utc <= ?")
            cp_params.append(as_of_utc)
        closed_rows = conn.execute(
            f"SELECT period, closed_at, entry_count FROM closed_periods WHERE {' AND '.join(cp_clauses)}",
            cp_params,
        ).fetchall()
        closed_map = {r["period"]: r for r in closed_rows}

        le_clauses: list[str] = []
        le_params: list[str] = []
        if as_of_utc:
            le_clauses.append("le.recorded_at_utc <= ?")
            le_params.append(as_of_utc)
        where_sql = f"WHERE {' AND '.join(le_clauses)}" if le_clauses else ""
        le_rows = conn.execute(
            f"""
            SELECT le.period, le.country, le.order_id, le.merchant_id, le.rider_id, le.currency, o.country AS ord_country
            FROM ledger_entries le
            LEFT JOIN orders o ON o.order_id = le.order_id
            {where_sql}
            """,
            le_params,
        ).fetchall()

        counts: dict[str, int] = {}
        for r in le_rows:
            c = r["country"] or r["ord_country"] or self.ledger.infer_country(
                conn, order_id=r["order_id"], merchant_id=r["merchant_id"], entity_id=r["rider_id"], currency=r["currency"]
            )
            if c.upper() == country:
                p = r["period"]
                counts[p] = counts.get(p, 0) + 1

        all_periods = sorted(set(counts.keys()) | set(closed_map.keys()))
        periods_out = []
        for p in all_periods:
            cp = closed_map.get(p)
            periods_out.append(
                {
                    "period": p,
                    "closed": cp is not None,
                    "closed_at": cp["closed_at"] if cp else None,
                    "entry_count": counts.get(p, int(cp["entry_count"]) if cp else 0),
                }
            )

        return 200, {
            "ok": True,
            "country": country,
            "periods": periods_out,
        }

    def recalculate_rebates(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        recalc_id = str(payload.get("recalc_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        recalculated_at = str(payload.get("recalculated_at") or now_utc_iso()).strip()

        try:
            year = int(payload.get("year"))
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "INVALID_YEAR"}

        if not recalc_id or not country:
            return 400, {"ok": False, "error": "INVALID_REBATE_PAYLOAD"}

        try:
            recalc_utc = to_utc_key(recalculated_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT response_json FROM rebate_recalculations WHERE recalc_id = ?",
            (recalc_id,),
        ).fetchone()
        if existing:
            return 200, json.loads(existing["response_json"])

        resolved_period = self.ledger.resolve_open_period(
            conn, country, f"{year}-12-31T23:59:59Z", recalculated_at
        )

        # 读取截至 recalculated_at 最新已发布的国家规则
        latest_rule_row = conn.execute(
            """
            SELECT * FROM rules
            WHERE country = ? AND published_at_utc <= ?
            ORDER BY effective_from_utc DESC, published_at_utc DESC, seq DESC
            LIMIT 1
            """,
            (country, recalc_utc),
        ).fetchone()
        if not latest_rule_row:
            return 404, {"ok": False, "error": "RULE_NOT_FOUND"}
        latest_rule = self.rules._row_to_spec(latest_rule_row)
        ccy = latest_rule.settlement_currency
        dec = latest_rule.currency_decimals

        # 获取全年截至 recalculated_at 已完单的所有订单
        orders = conn.execute(
            """
            SELECT * FROM orders
            WHERE country = ?
              AND status = 'COMPLETED'
              AND substr(occurred_at_utc, 1, 4) = ?
              AND settled_recorded_at_utc <= ?
            ORDER BY occurred_at_utc ASC, order_id ASC
            """,
            (country, str(year), recalc_utc),
        ).fetchall()

        # 按年度门店过户归属（ASSUME_LIABILITIES 全年并入新商家；CLEAN_CUTOFF 各自归原商家）
        by_merchant_month: dict[str, dict[str, list[sqlite3.Row]]] = {}
        orig_merchants_migrated: dict[str, set[str]] = {}
        active_merchants_set: set[str] = set()

        for o in orders:
            eff_m, eff_a = self.orgs.resolve_annual_store_owner(
                conn, o["store_id"], o["merchant_id_at_occ"], o["agent_id_at_occ"], recalc_utc
            )
            if not eff_m:
                continue
            active_merchants_set.add(eff_m)
            if o["merchant_id_at_occ"] and o["merchant_id_at_occ"] != eff_m:
                orig_merchants_migrated.setdefault(eff_m, set()).add(o["merchant_id_at_occ"])
            month = o["occurred_at_utc"][:7]
            by_merchant_month.setdefault(eff_m, {}).setdefault(month, []).append(o)

        adjustments: list[dict] = []
        for eff_m in sorted(by_merchant_month.keys()):
            months_map = by_merchant_month[eff_m]
            annual_net_gmv = ZERO
            exp_plat_total = ZERO
            exp_agent_total = ZERO
            booked_plat_total = ZERO
            booked_agent_total = ZERO
            eff_agent: str | None = None

            for month in sorted(months_map.keys()):
                m_orders = months_map[month]
                last_o = m_orders[-1]
                _, eff_agent = self.orgs.resolve_annual_store_owner(
                    conn, last_o["store_id"], last_o["merchant_id_at_occ"], last_o["agent_id_at_occ"], recalc_utc
                )

                # 解析截至 recalculated_at 最新的协议或国家阶梯
                ov_row = conn.execute(
                    """
                    SELECT commission_tiers_json FROM contract_overrides
                    WHERE ((target_type = 'STORE' AND target_id = ?) OR (target_type = 'MERCHANT' AND target_id = ?))
                      AND recorded_at_utc <= ?
                      AND effective_from_utc <= ?
                    ORDER BY CASE WHEN target_type = 'STORE' THEN 0 ELSE 1 END ASC,
                             effective_from_utc DESC, recorded_at_utc DESC, seq DESC
                    LIMIT 1
                    """,
                    (last_o["store_id"], eff_m, recalc_utc, last_o["occurred_at_utc"]),
                ).fetchone()
                tiers = json.loads(ov_row["commission_tiers_json"]) if ov_row else latest_rule.commission_tiers

                month_gmv = ZERO
                for o in m_orders:
                    oid = o["order_id"]
                    splits = json.loads(o["splits_json"])
                    fx = Decimal(o["fx_rate_used"]) if o["fx_rate_used"] else Decimal("1")
                    orig_gmv = (
                        Decimal(o["commission_base_gmv"])
                        if o["commission_base_gmv"] is not None
                        else Decimal(o["goods_net"] or "0")
                    )
                    if o["commission_charged_platform"] is not None:
                        c_plat = Decimal(o["commission_charged_platform"])
                    else:
                        dp = json.loads(o["delivery_pricing_json"])
                        cust_deliv = quantize_amount(Decimal(dp["customer_delivery_fee"]) * fx, dec)
                        c_plat = Decimal(splits["platform_net"]) - (cust_deliv - Decimal(splits["rider_net"]))
                    c_agent = (
                        Decimal(o["commission_charged_agent"])
                        if o["commission_charged_agent"] is not None
                        else Decimal(splits["agent_net"])
                    )

                    ref_rows = conn.execute(
                        """
                        SELECT comm_base_reversed, comm_plat_reversed, comm_agent_reversed
                        FROM order_refunds
                        WHERE order_id = ? AND status = 'APPLIED' AND recorded_at_utc <= ?
                        """,
                        (oid, recalc_utc),
                    ).fetchall()
                    rev_gmv = sum((Decimal(r["comm_base_reversed"]) for r in ref_rows), ZERO)
                    rev_plat = sum((Decimal(r["comm_plat_reversed"]) for r in ref_rows), ZERO)
                    rev_agent = sum((Decimal(r["comm_agent_reversed"]) for r in ref_rows), ZERO)

                    month_gmv += max(ZERO, orig_gmv - rev_gmv)
                    booked_plat_total += c_plat - rev_plat
                    booked_agent_total += c_agent - rev_agent

                annual_net_gmv += month_gmv
                ep_m, ea_m = self.rules.compute_cumulative_commission(tiers, month_gmv)
                exp_plat_total += quantize_amount(ep_m, dec)
                exp_agent_total += quantize_amount(ea_m, dec)

            # 计算年度达标返点（取 min_annual_gmv <= annual_net_gmv 的最高档）
            rebate_rate = ZERO
            if latest_rule.annual_rebate_tiers:
                eligible_tiers = [
                    t
                    for t in latest_rule.annual_rebate_tiers
                    if annual_net_gmv >= Decimal(str(t.get("min_annual_gmv", "0")))
                ]
                if eligible_tiers:
                    best_tier = max(
                        eligible_tiers, key=lambda t: Decimal(str(t.get("min_annual_gmv", "0")))
                    )
                    rebate_rate = Decimal(str(best_tier.get("rebate_rate", "0")))
            rebate_amt = quantize_amount(annual_net_gmv * rebate_rate, dec)
            exp_plat_after_rebate = quantize_amount(exp_plat_total - rebate_amt, dec)

            # 统计已入账的月度清算/年度重算 ADJUSTMENT（含因 ASSUME_LIABILITIES 并入且已无剩余订单的原商家调整额）
            adj_order_ids: list[str] = [f"REB_{year}_{eff_m}"]
            adj_merchants = [eff_m]
            for old_m in orig_merchants_migrated.get(eff_m, set()):
                if old_m not in active_merchants_set:
                    adj_merchants.append(old_m)
                    adj_order_ids.append(f"REB_{year}_{old_m}")

            for m_target in adj_merchants:
                brk_rows = conn.execute(
                    """
                    SELECT platform_delta, agent_delta FROM ledger_entries
                    WHERE entry_type = 'ADJUSTMENT'
                      AND currency = ?
                      AND recorded_at_utc <= ?
                      AND (order_id LIKE ? OR order_id = ?)
                    """,
                    (ccy, recalc_utc, f"BRK_{year}-%_{m_target}", f"REB_{year}_{m_target}"),
                ).fetchall()
                booked_plat_total += sum((Decimal(r["platform_delta"]) for r in brk_rows), ZERO)
                booked_agent_total += sum((Decimal(r["agent_delta"]) for r in brk_rows), ZERO)

            delta_plat = quantize_amount(exp_plat_after_rebate - booked_plat_total, dec)
            delta_agent = quantize_amount(exp_agent_total - booked_agent_total, dec)
            delta_merch = quantize_amount(-(delta_plat + delta_agent), dec)

            if delta_plat == ZERO and delta_agent == ZERO and delta_merch == ZERO:
                continue

            self.ledger.record_ledger_entry(
                conn,
                order_id=f"REB_{year}_{eff_m}",
                entry_type="ADJUSTMENT",
                country=country,
                currency=ccy,
                decimals=dec,
                merchant_id=eff_m,
                agent_id=eff_agent,
                rider_id=None,
                merchant_delta=delta_merch,
                platform_delta=delta_plat,
                agent_delta=delta_agent,
                rider_delta=quantize_amount(ZERO, dec),
                tax_delta=quantize_amount(ZERO, dec),
                customer_cash_delta=quantize_amount(ZERO, dec),
                occurred_at=recalculated_at,
                recorded_at=recalculated_at,
                explanation=f"Annual {year} rebate and progressive commission recalculation",
                meta={"recalc_id": recalc_id, "annual_net_gmv": str(annual_net_gmv), "rebate_rate": str(rebate_rate)},
                period_override=resolved_period,
            )

            check_stage_fault("FAIL_MID_SETTLEMENT")

            for eid, amt in ((eff_m, delta_merch), (eff_agent, delta_agent), ("PLATFORM", delta_plat)):
                if eid and amt != ZERO:
                    self.ledger.post_movement(
                        conn,
                        entity_id=eid,
                        currency=ccy,
                        decimals=dec,
                        movement_type="REBATE_RECALCULATION",
                        settled_delta=amt,
                        ref_type="REBATE_RECALC",
                        ref_id=f"{recalc_id}:{eff_m}",
                        occurred_at=recalculated_at,
                        recorded_at=recalculated_at,
                    )

            adjustments.append(
                {
                    "merchant_id": eff_m,
                    "currency": ccy,
                    "delta_merchant_net": fmt_amount(delta_merch, dec),
                    "delta_platform_net": fmt_amount(delta_plat, dec),
                    "delta_agent_net": fmt_amount(delta_agent, dec),
                }
            )

        resp = {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": resolved_period,
            "adjustments": adjustments,
        }
        conn.execute(
            """
            INSERT INTO rebate_recalculations(
                recalc_id, country, year, resolved_period, response_json,
                recalculated_at, recalculated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                recalc_id,
                country,
                year,
                resolved_period,
                json.dumps(resp, ensure_ascii=False),
                recalculated_at,
                recalc_utc,
            ),
        )
        return 200, resp

    def get_audit_snapshot(self, conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
        actor_id = get_actor_id()
        if actor_id != "HQ":
            nodes = self.orgs.load_org_snapshot(conn)
            actor_node = nodes.get(actor_id)
            if not actor_node or actor_node["node_type"] != "HQ":
                return 403, {"ok": False, "error": "FORBIDDEN"}

        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        # 1. Orders
        o_where = "WHERE recorded_at_utc <= ?" if as_of_utc else ""
        o_params = [as_of_utc] if as_of_utc else []
        ord_rows = conn.execute(
            f"SELECT * FROM orders {o_where} ORDER BY ordered_at_utc ASC, order_id ASC",
            o_params,
        ).fetchall()
        orders_out = []
        for o in ord_rows:
            st = o["status"]
            fs = o["funds_stage"]
            if as_of_utc:
                if o["settled_recorded_at_utc"] and o["settled_recorded_at_utc"] > as_of_utc:
                    st = "CREATED"
                    fs = "NONE"
                elif fs == "RELEASED" and o["release_recorded_at_utc"] and o["release_recorded_at_utc"] > as_of_utc:
                    fs = "PENDING"
            orders_out.append(
                {
                    "order_id": o["order_id"],
                    "country": o["country"],
                    "store_id": o["store_id"],
                    "status": st,
                    "funds_stage": fs,
                    "settlement_currency": o["settlement_currency"] or o["order_currency"],
                }
            )

        # 2. Ledger entries
        le_where = "WHERE le.recorded_at_utc <= ?" if as_of_utc else ""
        le_rows = conn.execute(
            f"""
            SELECT le.*, o.country AS ord_country
            FROM ledger_entries le
            LEFT JOIN orders o ON o.order_id = le.order_id
            {le_where}
            ORDER BY le.seq ASC
            """,
            o_params,
        ).fetchall()
        ledger_out = [
            {
                "entry_id": r["entry_id"],
                "order_id": r["order_id"],
                "entry_type": r["entry_type"],
                "country": r["country"] or r["ord_country"] or "GLOBAL",
                "period": r["period"],
                "currency": r["currency"],
                "merchant_id": r["merchant_id"],
                "agent_id": r["agent_id"],
                "rider_id": r["rider_id"],
                "merchant_delta": r["merchant_delta"],
                "platform_delta": r["platform_delta"],
                "agent_delta": r["agent_delta"],
                "rider_delta": r["rider_delta"],
                "tax_delta": r["tax_delta"],
                "customer_cash_delta": r["customer_cash_delta"],
                "occurred_at": r["occurred_at"],
                "recorded_at": r["recorded_at"],
            }
            for r in le_rows
        ]

        # 3. Accounts
        accounts_out = []
        if as_of_utc:
            mv_rows = conn.execute(
                """
                SELECT * FROM account_movements
                WHERE recorded_at_utc <= ?
                ORDER BY entity_id ASC, currency ASC, recorded_at_utc ASC, id ASC
                """,
                (as_of_utc,),
            ).fetchall()
            grouped: dict[tuple[str, str], dict[str, Decimal]] = {}
            for mv in mv_rows:
                key = (mv["entity_id"], mv["currency"])
                st = grouped.setdefault(
                    key,
                    {
                        "pending": ZERO,
                        "settled": ZERO,
                        "frozen": ZERO,
                        "debt": ZERO,
                        "withdrawn": ZERO,
                        "pending_withdrawal": ZERO,
                    },
                )
                _apply_balance_state(
                    st,
                    Decimal(mv["pending_delta"]),
                    Decimal(mv["settled_delta"]),
                    Decimal(mv["frozen_delta"]),
                    Decimal(mv["debt_delta"]),
                    Decimal(mv["withdrawn_delta"]),
                    Decimal(mv["pending_withdrawal_delta"]),
                )
            for (eid, ccy), st in sorted(grouped.items()):
                dec = self.rules.get_currency_decimals(conn, ccy)
                avail = max(ZERO, st["settled"] - st["withdrawn"] - st["pending_withdrawal"] - st["frozen"])
                accounts_out.append(
                    {
                        "entity_id": eid,
                        "currency": ccy,
                        "pending_balance": fmt_amount(st["pending"], dec),
                        "settled_balance": fmt_amount(st["settled"], dec),
                        "frozen_balance": fmt_amount(st["frozen"], dec),
                        "debt_balance": fmt_amount(st["debt"], dec),
                        "withdrawn_total": fmt_amount(st["withdrawn"], dec),
                        "pending_withdrawal": fmt_amount(st["pending_withdrawal"], dec),
                        "available_balance": fmt_amount(avail, dec),
                    }
                )
        else:
            bal_rows = conn.execute(
                "SELECT * FROM account_balances ORDER BY entity_id ASC, currency ASC"
            ).fetchall()
            for b in bal_rows:
                dec = self.rules.get_currency_decimals(conn, b["currency"])
                avail = max(
                    ZERO,
                    Decimal(b["settled_balance"])
                    - Decimal(b["withdrawn_total"])
                    - Decimal(b["pending_withdrawal"])
                    - Decimal(b["frozen_balance"]),
                )
                accounts_out.append(
                    {
                        "entity_id": b["entity_id"],
                        "currency": b["currency"],
                        "pending_balance": b["pending_balance"],
                        "settled_balance": b["settled_balance"],
                        "frozen_balance": b["frozen_balance"],
                        "debt_balance": b["debt_balance"],
                        "withdrawn_total": b["withdrawn_total"],
                        "pending_withdrawal": b["pending_withdrawal"],
                        "available_balance": fmt_amount(avail, dec),
                    }
                )

        # 4. Campaigns
        camp_rows = conn.execute(
            f"SELECT * FROM campaigns {o_where} ORDER BY campaign_id ASC",
            o_params,
        ).fetchall()
        campaigns_out = []
        for c in camp_rows:
            dec = self.rules.get_currency_decimals(conn, c["currency"])
            u_clauses = ["campaign_id = ?", "status = 'USED'"]
            u_params: list[str] = [c["campaign_id"]]
            if as_of_utc:
                u_clauses.append("recorded_at_utc <= ?")
                u_params.append(as_of_utc)
            u_rows = conn.execute(
                f"SELECT subsidy_amount FROM campaign_usages WHERE {' AND '.join(u_clauses)}",
                u_params,
            ).fetchall()
            used = sum((Decimal(u["subsidy_amount"]) for u in u_rows), ZERO)
            cap = Decimal(c["budget_cap"])
            rem = max(ZERO, cap - used)
            campaigns_out.append(
                {
                    "campaign_id": c["campaign_id"],
                    "currency": c["currency"],
                    "budget_cap": fmt_amount(cap, dec),
                    "budget_used": fmt_amount(used, dec),
                    "budget_remaining": fmt_amount(rem, dec),
                }
            )

        # 5. Closed periods
        cp_where = "WHERE closed_at_utc <= ?" if as_of_utc else ""
        cp_rows = conn.execute(
            f"SELECT country, period, closed_at FROM closed_periods {cp_where} ORDER BY country ASC, period ASC",
            o_params,
        ).fetchall()
        closed_out = [
            {"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
            for r in cp_rows
        ]

        # 6. Withdrawals
        wd_rows = conn.execute(
            f"SELECT * FROM withdrawals {o_where} ORDER BY seq ASC",
            o_params,
        ).fetchall()
        withdrawals_out = []
        for w in wd_rows:
            wst = w["status"]
            if as_of_utc:
                if wst == "RETURNED" and w["returned_at_utc"] and w["returned_at_utc"] > as_of_utc:
                    wst = "RECONCILED" if (w["reconciled_at_utc"] and w["reconciled_at_utc"] <= as_of_utc) else "PENDING"
                elif wst == "RECONCILED" and w["reconciled_at_utc"] and w["reconciled_at_utc"] > as_of_utc:
                    wst = "PENDING"
            withdrawals_out.append(
                {
                    "withdrawal_id": w["withdrawal_id"],
                    "entity_id": w["entity_id"],
                    "amount": w["amount"],
                    "currency": w["currency"],
                    "payout_currency": w["payout_currency"],
                    "payout_amount": w["payout_amount"],
                    "status": wst,
                }
            )

        # 7. Bank statements
        bs_rows = conn.execute(
            f"SELECT * FROM bank_statements {o_where} ORDER BY seq ASC",
            o_params,
        ).fetchall()
        bs_out = [
            {
                "bank_txn_id": b["bank_txn_id"],
                "entity_id": b["entity_id"],
                "currency": b["currency"],
                "paid_amount": b["paid_amount"],
                "bank_fee": b["bank_fee"],
                "status": b["status"],
            }
            for b in bs_rows
        ]

        # 8. Pending out-of-order events
        po_where = "WHERE created_at_utc <= ?" if as_of_utc else ""
        po_rows = conn.execute(
            f"SELECT order_id, event_type, event_id FROM pending_order_events {po_where} ORDER BY id ASC",
            o_params,
        ).fetchall()
        pending_out = [
            {"type": "ORDER_EVENT", "order_id": p["order_id"], "event_type": p["event_type"], "event_id": p["event_id"]}
            for p in po_rows
        ]
        for b in bs_out:
            if b["status"] == "UNMATCHED":
                pending_out.append({"type": "BANK_STATEMENT", "bank_txn_id": b["bank_txn_id"]})

        return 200, {
            "ok": True,
            "as_of": as_of if as_of else None,
            "orders": orders_out,
            "ledger_entries": ledger_out,
            "accounts": accounts_out,
            "campaigns": campaigns_out,
            "closed_periods": closed_out,
            "withdrawals": withdrawals_out,
            "bank_statements": bs_out,
            "pending_out_of_order": pending_out,
        }
