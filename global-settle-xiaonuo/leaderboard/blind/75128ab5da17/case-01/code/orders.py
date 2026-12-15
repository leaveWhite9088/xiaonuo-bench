# -*- coding: utf-8 -*-
"""订单创建、乱序暂存汇合、优惠券分摊、超额累进分账、多次部分售后退款与账本解释。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from campaigns import CampaignConflictError, CampaignService
from db import check_stage_fault
from fx import FxService
from ledger import LedgerService
from money import (
    ONE,
    ZERO,
    ValidationError,
    allocate_proportional,
    fmt_amount,
    fmt_rate,
    quantize_amount,
    to_decimal,
    to_non_negative_decimal,
)
from orgs import OrgService
from rules import RuleService, RuleSpec
from time_utils import now_utc_iso, period_of, to_utc_key

VALID_CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
VALID_FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}
VALID_REFUND_REASONS = {
    "ORDER_ABORTED",
    "FOOD_QUALITY",
    "MISSING_ITEM",
    "MERCHANT_DELAY",
    "GOODWILL",
}
MERCHANT_FAULT_REFUND_REASONS = {"FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY"}


class OrderService:
    def __init__(
        self,
        orgs: OrgService,
        rules: RuleService,
        ledger: LedgerService,
        campaigns: CampaignService,
        fx: FxService,
    ) -> None:
        self.orgs = orgs
        self.rules = rules
        self.ledger = ledger
        self.campaigns = campaigns
        self.fx = fx

    def create_order(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        channel = str(payload.get("channel") or "APP").strip()
        order_id = str(payload.get("order_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        store_id = str(payload.get("store_id") or "").strip()
        rider_id = payload.get("rider_id")
        if rider_id is not None:
            rider_id = str(rider_id).strip() or None
        order_currency = str(payload.get("order_currency") or "").strip().upper()
        lines = payload.get("lines")
        ordered_at = str(payload.get("ordered_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not event_id or not order_id or not country or not store_id or not order_currency:
            return 400, {"ok": False, "error": "MISSING_REQUIRED_FIELDS"}

        if not isinstance(lines, list) or not lines:
            return 400, {"ok": False, "error": "EMPTY_ORDER_LINES"}

        dup_evt = conn.execute(
            "SELECT resource_id FROM idempotency_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if dup_evt:
            ord_row = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": ord_row["status"] if ord_row else "CREATED",
            }

        existing_ord = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if existing_ord:
            conn.execute(
                """
                INSERT OR IGNORE INTO idempotency_events(event_id, event_type, resource_id, response_json, created_at)
                VALUES (?, 'ORDER_CREATE', ?, ?, ?)
                """,
                (event_id, order_id, json.dumps({"status": existing_ord["status"]}), recorded_at),
            )
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": existing_ord["status"],
            }

        try:
            ordered_at_utc = to_utc_key(ordered_at)
            recorded_at_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        try:
            customer_paid = to_non_negative_decimal(payload.get("customer_paid"), "customer_paid")
            raw_tax = payload.get("tax_charged")
            tax_charged_str: str | None = None
            if raw_tax is not None:
                tax_charged_str = str(to_non_negative_decimal(raw_tax, "tax_charged"))

            raw_fx = payload.get("fx_rate")
            fx_val = ONE
            fx_str: str | None = None
            if raw_fx is not None:
                fx_val = to_decimal(raw_fx, "fx_rate")
                if fx_val <= ZERO:
                    return 400, {"ok": False, "error": "INVALID_FX_RATE"}
                fx_str = str(fx_val)

            dp = payload.get("delivery_pricing") or {}
            dp_clean = {
                "customer_delivery_fee": str(to_non_negative_decimal(dp.get("customer_delivery_fee", "0"), "customer_delivery_fee")),
                "rider_base_fee": str(to_non_negative_decimal(dp.get("rider_base_fee", "0"), "rider_base_fee")),
                "distance_surcharge": str(to_non_negative_decimal(dp.get("distance_surcharge", "0"), "distance_surcharge")),
                "weather_surcharge": str(to_non_negative_decimal(dp.get("weather_surcharge", "0"), "weather_surcharge")),
                "night_surcharge": str(to_non_negative_decimal(dp.get("night_surcharge", "0"), "night_surcharge")),
            }

            parsed_lines: list[dict] = []
            for idx, ln in enumerate(lines):
                if not isinstance(ln, dict):
                    return 400, {"ok": False, "error": "INVALID_LINE_ITEM"}
                lid = str(ln.get("line_id") or f"L{idx + 1}").strip()
                sku = str(ln.get("sku") or "").strip()
                cat = str(ln.get("category") or "DEFAULT").strip()
                up = to_non_negative_decimal(ln.get("unit_price"), f"lines[{idx}].unit_price")
                qty = ln.get("qty")
                if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
                    return 400, {"ok": False, "error": "INVALID_LINE_QTY"}
                parsed_lines.append(
                    {"line_id": lid, "sku": sku, "category": cat, "unit_price": str(up), "qty": qty}
                )
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

        store_status = self.orgs.get_store_status(conn, store_id, ordered_at_utc)
        if store_status != "ACTIVE":
            return 409, {"ok": False, "error": "STORE_NOT_ACTIVE", "store_status": store_status}

        rule_hint = self.rules.resolve_active_rule(conn, country, ordered_at_utc)
        dec = rule_hint.currency_decimals if rule_hint else self.rules.get_currency_decimals(conn, order_currency)

        if rule_hint and order_currency != rule_hint.settlement_currency and raw_fx is None:
            fx_q = self.fx.resolve_quote(
                conn,
                order_currency,
                rule_hint.settlement_currency,
                ordered_at[:10],
                as_of_utc=recorded_at_utc,
            )
            if not fx_q:
                return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            fx_val = fx_q.rate
            fx_str = fmt_rate(fx_val, 4)

        coupons = payload.get("coupons") or []
        try:
            coupon_allocs = self.campaigns.consume_order_coupons(
                conn,
                order_id=order_id,
                lines=parsed_lines,
                fx=fx_val,
                decimals=dec,
                ordered_at_utc=ordered_at_utc,
                recorded_at=recorded_at,
                recorded_at_utc=recorded_at_utc,
                coupons_payload=coupons,
            )
        except CampaignConflictError as exc:
            conn.rollback()
            return 409, {"ok": False, "error": "CAMPAIGN_CONFLICT", "detail": str(exc)}
        except ValidationError as exc:
            conn.rollback()
            return 400, {"ok": False, "error": "INVALID_COUPON", "detail": str(exc)}

        total_merch_disc = sum((a.merchant_discount for a in coupon_allocs), ZERO)
        total_plat_sub = sum((a.platform_subsidy for a in coupon_allocs), ZERO)
        total_agent_sub = sum((a.agent_subsidy for a in coupon_allocs), ZERO)

        clean_lines = [
            (
                order_id,
                ln["line_id"],
                ln["sku"],
                ln["category"],
                ln["unit_price"],
                ln["qty"],
                idx,
                fmt_amount(coupon_allocs[idx].merchant_discount, dec),
                fmt_amount(coupon_allocs[idx].platform_subsidy, dec),
                fmt_amount(coupon_allocs[idx].agent_subsidy, dec),
                "0",
            )
            for idx, ln in enumerate(parsed_lines)
        ]

        conn.execute(
            """
            INSERT INTO orders(
                order_id, event_id, channel, country, store_id, rider_id,
                order_currency, fx_rate_used, tax_charged, coupons_json,
                delivery_pricing_json, customer_paid, status, funds_stage,
                merchant_coupon_discount, platform_coupon_subsidy, agent_coupon_subsidy,
                ordered_at, ordered_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'NONE', ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                event_id,
                channel,
                country,
                store_id,
                rider_id,
                order_currency,
                fx_str,
                tax_charged_str,
                json.dumps(coupons, ensure_ascii=False),
                json.dumps(dp_clean, ensure_ascii=False),
                str(customer_paid),
                fmt_amount(total_merch_disc, dec),
                fmt_amount(total_plat_sub, dec),
                fmt_amount(total_agent_sub, dec),
                ordered_at,
                ordered_at_utc,
                recorded_at,
                recorded_at_utc,
            ),
        )
        conn.executemany(
            """
            INSERT INTO order_lines(
                order_id, line_id, sku, category, unit_price, qty, line_index,
                merchant_discount, platform_subsidy, agent_subsidy, refunded_amount
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            clean_lines,
        )
        conn.execute(
            """
            INSERT INTO idempotency_events(event_id, event_type, resource_id, response_json, created_at)
            VALUES (?, 'ORDER_CREATE', ?, ?, ?)
            """,
            (event_id, order_id, json.dumps({"status": "CREATED"}), recorded_at),
        )

        # 汇合乱序先到的 complete / cancel / refund 暂存事件
        final_status = "CREATED"
        pending_rows = conn.execute(
            """
            SELECT id, event_type, payload_json
            FROM pending_order_events
            WHERE order_id = ?
            ORDER BY id ASC
            """,
            (order_id,),
        ).fetchall()

        if pending_rows:
            conn.execute("DELETE FROM pending_order_events WHERE order_id = ?", (order_id,))
            deferred_refunds: list[dict] = []
            for p_row in pending_rows:
                p_payload = json.loads(p_row["payload_json"])
                if p_row["event_type"] == "COMPLETE":
                    st, resp = self.complete_order(conn, order_id, p_payload)
                    if st == 200:
                        final_status = resp.get("status", final_status)
                elif p_row["event_type"] == "CANCEL":
                    st, resp = self.cancel_order(conn, order_id, p_payload)
                    if st == 200:
                        final_status = resp.get("status", final_status)
                elif p_row["event_type"] == "REFUND":
                    deferred_refunds.append(p_payload)

            for r_payload in deferred_refunds:
                self.refund_order(conn, order_id, r_payload)

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": final_status,
        }

    def _compute_goods_and_tax(
        self,
        lines: list[sqlite3.Row],
        rule: RuleSpec,
        fx: Decimal,
        tax_charged_override: str | None,
        retain_ratio: Decimal = ONE,
    ) -> tuple[Decimal, Decimal, Decimal, dict[str, str], list[dict]]:
        """计算扣除商家自担券后的商品不含税净额、抽成基数 GMV、税额、税率明细与行分配明细。"""
        dec = rule.currency_decimals
        gross_ex_tax_mode = rule.ext_config.get("commission_base_mode") == "GROSS_EX_TAX"

        line_data: list[dict] = []
        for ln in lines:
            cat = ln["category"]
            rate = rule.category_tax_rates.get(cat, rule.default_tax_rate)
            orig_amt = quantize_amount(Decimal(ln["unit_price"]) * Decimal(ln["qty"]) * fx, dec)
            keys = ln.keys()
            merch_disc = Decimal(ln["merchant_discount"]) if "merchant_discount" in keys and ln["merchant_discount"] else ZERO
            plat_sub = Decimal(ln["platform_subsidy"]) if "platform_subsidy" in keys and ln["platform_subsidy"] else ZERO
            agent_sub = Decimal(ln["agent_subsidy"]) if "agent_subsidy" in keys and ln["agent_subsidy"] else ZERO
            eff_amt = max(ZERO, quantize_amount(orig_amt - merch_disc, dec))
            cust_line_paid = max(ZERO, quantize_amount(eff_amt - plat_sub - agent_sub, dec))
            line_data.append(
                {
                    "line_id": ln["line_id"],
                    "category": cat,
                    "rate": rate,
                    "orig_amt": orig_amt,
                    "eff_amt": eff_amt,
                    "merch_disc": merch_disc,
                    "plat_sub": plat_sub,
                    "agent_sub": agent_sub,
                    "cust_line_paid": cust_line_paid,
                }
            )

        tax_by_cat: dict[str, Decimal] = {}
        for ld in line_data:
            tax_by_cat.setdefault(ld["category"], quantize_amount(ZERO, dec))

        eff_items = [quantize_amount(ld["eff_amt"] * retain_ratio, dec) for ld in line_data]
        orig_items = [quantize_amount(ld["orig_amt"] * retain_ratio, dec) for ld in line_data]
        if retain_ratio != ONE and line_data:
            target_eff = quantize_amount(sum((ld["eff_amt"] for ld in line_data), ZERO) * retain_ratio, dec)
            diff = target_eff - sum(eff_items, ZERO)
            if diff != ZERO:
                max_i = max(range(len(eff_items)), key=lambda i: eff_items[i])
                eff_items[max_i] = quantize_amount(eff_items[max_i] + diff, dec)

        line_allocs: list[dict] = []
        if rule.tax_mode == "INCLUSIVE":
            goods_net = quantize_amount(ZERO, dec)
            goods_gross_ex_tax = quantize_amount(ZERO, dec)
            total_tax = quantize_amount(ZERO, dec)
            for idx, ld in enumerate(line_data):
                lgross = eff_items[idx]
                lnet = quantize_amount(lgross / (ONE + ld["rate"]), dec)
                ltax = quantize_amount(lgross - lnet, dec)
                orig_ex_tax = quantize_amount(orig_items[idx] / (ONE + ld["rate"]), dec)
                goods_net += lnet
                goods_gross_ex_tax += orig_ex_tax
                total_tax += ltax
                tax_by_cat[ld["category"]] = quantize_amount(tax_by_cat[ld["category"]] + ltax, dec)
                line_allocs.append(
                    {
                        "line_id": ld["line_id"],
                        "category": ld["category"],
                        "rate": str(ld["rate"]),
                        "cust_paid_gross": fmt_amount(quantize_amount(ld["cust_line_paid"] * retain_ratio, dec), dec),
                        "eff_gross": fmt_amount(lgross, dec),
                        "net": fmt_amount(lnet, dec),
                        "tax": fmt_amount(ltax, dec),
                    }
                )
        else:
            goods_net = quantize_amount(sum(eff_items, ZERO), dec)
            goods_gross_ex_tax = quantize_amount(sum(orig_items, ZERO), dec)
            if tax_charged_override is not None:
                full_tax = quantize_amount(Decimal(tax_charged_override) * fx, dec)
                total_tax = quantize_amount(full_tax * retain_ratio, dec)
                weights = [eff_items[i] * line_data[i]["rate"] for i in range(len(line_data))]
                if sum(weights, ZERO) <= ZERO:
                    weights = eff_items
                line_taxes = allocate_proportional(total_tax, weights, dec)
            else:
                line_taxes = [quantize_amount(eff_items[i] * line_data[i]["rate"], dec) for i in range(len(line_data))]
                total_tax = quantize_amount(sum(line_taxes, ZERO), dec)

            for idx, ld in enumerate(line_data):
                ltax = line_taxes[idx]
                lnet = eff_items[idx]
                tax_by_cat[ld["category"]] = quantize_amount(tax_by_cat[ld["category"]] + ltax, dec)
                cust_gross = max(
                    ZERO,
                    quantize_amount(lnet + ltax - (ld["plat_sub"] + ld["agent_sub"]) * retain_ratio, dec),
                )
                line_allocs.append(
                    {
                        "line_id": ld["line_id"],
                        "category": ld["category"],
                        "rate": str(ld["rate"]),
                        "cust_paid_gross": fmt_amount(cust_gross, dec),
                        "eff_gross": fmt_amount(lnet + ltax, dec),
                        "net": fmt_amount(lnet, dec),
                        "tax": fmt_amount(ltax, dec),
                    }
                )

        comm_base = goods_gross_ex_tax if gross_ex_tax_mode else goods_net
        tax_breakdown = {cat: fmt_amount(val, dec) for cat, val in tax_by_cat.items()}
        return (
            quantize_amount(goods_net, dec),
            quantize_amount(comm_base, dec),
            quantize_amount(total_tax, dec),
            tax_breakdown,
            line_allocs,
        )

    def _merchant_monthly_active_gmv(
        self,
        conn: sqlite3.Connection,
        merchant_id: str | None,
        country: str,
        period: str,
    ) -> Decimal:
        """统计商家当月已完成且扣除已退货部分后的有效累计 GMV。"""
        if not merchant_id:
            return ZERO
        rows = conn.execute(
            """
            SELECT order_id, goods_net, commission_base_gmv
            FROM orders
            WHERE merchant_id_at_occ = ?
              AND country = ?
              AND status = 'COMPLETED'
              AND substr(occurred_at_utc, 1, 7) = ?
            """,
            (merchant_id, country, period),
        ).fetchall()
        total = ZERO
        for r in rows:
            base = Decimal(r["commission_base_gmv"]) if r["commission_base_gmv"] is not None else Decimal(r["goods_net"] or "0")
            ref_rows = conn.execute(
                "SELECT comm_base_reversed FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
                (r["order_id"],),
            ).fetchall()
            rev = sum((Decimal(rf["comm_base_reversed"]) for rf in ref_rows), ZERO)
            total += max(ZERO, base - rev)
        return total

    def _format_splits(
        self,
        dec: int,
        customer_paid: Decimal,
        merchant_net: Decimal,
        platform_net: Decimal,
        agent_net: Decimal,
        rider_net: Decimal,
        tax_amount: Decimal,
    ) -> dict[str, str]:
        return {
            "customer_paid": fmt_amount(customer_paid, dec),
            "merchant_net": fmt_amount(merchant_net, dec),
            "platform_net": fmt_amount(platform_net, dec),
            "agent_net": fmt_amount(agent_net, dec),
            "rider_net": fmt_amount(rider_net, dec),
            "tax_amount": fmt_amount(tax_amount, dec),
        }

    def complete_order(self, conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        completed_at = str(payload.get("completed_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()
        rider_override = payload.get("rider_id")
        if rider_override is not None:
            rider_override = str(rider_override).strip() or None

        if not event_id or not order_id:
            return 400, {"ok": False, "error": "MISSING_EVENT_OR_ORDER_ID"}

        try:
            completed_at_utc = to_utc_key(completed_at)
            recorded_at_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        dup_evt = conn.execute(
            "SELECT response_json FROM idempotency_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if dup_evt:
            ord_row = conn.execute(
                "SELECT status, settlement_currency, splits_json FROM orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if ord_row and ord_row["splits_json"]:
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": ord_row["status"],
                    "settlement_currency": ord_row["settlement_currency"],
                    "splits": json.loads(ord_row["splits_json"]),
                }
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": ord_row["status"] if ord_row else "PENDING_CREATE",
            }

        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not ord_row:
            conn.execute(
                """
                INSERT OR IGNORE INTO pending_order_events(order_id, event_type, event_id, payload_json, created_at_utc)
                VALUES (?, 'COMPLETE', ?, ?, ?)
                """,
                (order_id, event_id, json.dumps(payload, ensure_ascii=False), recorded_at_utc),
            )
            return 202, {
                "ok": True,
                "order_id": order_id,
                "duplicate": False,
                "status": "PENDING_CREATE",
            }

        if ord_row["status"] == "COMPLETED":
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "COMPLETED",
                "settlement_currency": ord_row["settlement_currency"],
                "splits": json.loads(ord_row["splits_json"]),
            }
        if ord_row["status"] == "CANCELLED":
            return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

        merchant_id, agent_id = self.orgs.resolve_store_ancestors(
            conn, ord_row["store_id"], at_utc=completed_at_utc
        )

        try:
            rule, commission_tiers, delay_days = self.rules.resolve_effective_terms(
                conn,
                ord_row["country"],
                ord_row["store_id"],
                merchant_id,
                ord_row["ordered_at_utc"],
                completed_at_utc,
            )
        except ValueError as exc:
            return 400, {"ok": False, "error": "RULE_NOT_FOUND", "detail": str(exc)}

        dec = rule.currency_decimals
        fx = Decimal(ord_row["fx_rate_used"]) if ord_row["fx_rate_used"] else ONE
        lines = conn.execute(
            "SELECT * FROM order_lines WHERE order_id = ? ORDER BY line_index ASC",
            (order_id,),
        ).fetchall()

        goods_net, comm_base_gmv, tax_amount, tax_breakdown, line_allocs = self._compute_goods_and_tax(
            lines, rule, fx, ord_row["tax_charged"], ONE
        )

        dp = json.loads(ord_row["delivery_pricing_json"])
        cust_deliv = quantize_amount(Decimal(dp["customer_delivery_fee"]) * fx, dec)
        rider_base = quantize_amount(Decimal(dp["rider_base_fee"]) * fx, dec)
        dist_fee = quantize_amount(Decimal(dp["distance_surcharge"]) * fx, dec)
        weather_fee = quantize_amount(Decimal(dp["weather_surcharge"]) * fx, dec)
        night_fee = quantize_amount(Decimal(dp["night_surcharge"]) * fx, dec)

        rider_id = rider_override or ord_row["rider_id"]
        rider_tier, rider_agent, _ = self.orgs.get_rider_info(conn, rider_id, completed_at_utc)
        if not agent_id and rider_agent:
            agent_id = rider_agent

        gold_rate = Decimal(str(rule.ext_config.get("gold_rider_bonus_rate", "0.10")))
        gold_bonus = quantize_amount(rider_base * gold_rate, dec) if rider_tier == "GOLD" else quantize_amount(ZERO, dec)
        rider_net = quantize_amount(rider_base + dist_fee + weather_fee + night_fee + gold_bonus, dec)

        period = period_of(completed_at)
        prev_gmv = self._merchant_monthly_active_gmv(conn, merchant_id, ord_row["country"], period)
        platform_comm, agent_comm = self.rules.compute_progressive_order_commission(
            commission_tiers, prev_gmv, comm_base_gmv, dec
        )

        keys = ord_row.keys()
        plat_sub = Decimal(ord_row["platform_coupon_subsidy"]) if "platform_coupon_subsidy" in keys and ord_row["platform_coupon_subsidy"] else ZERO
        agent_sub = Decimal(ord_row["agent_coupon_subsidy"]) if "agent_coupon_subsidy" in keys and ord_row["agent_coupon_subsidy"] else ZERO

        cust_paid = quantize_amount(Decimal(ord_row["customer_paid"]) * fx, dec)
        platform_net = quantize_amount(platform_comm + (cust_deliv - rider_net) - plat_sub, dec)
        agent_net = quantize_amount(agent_comm - agent_sub, dec)
        merchant_net = quantize_amount(cust_paid - platform_net - agent_net - rider_net - tax_amount, dec)

        splits = self._format_splits(dec, cust_paid, merchant_net, platform_net, agent_net, rider_net, tax_amount)

        self.ledger.record_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="SETTLEMENT",
            country=ord_row["country"],
            currency=rule.settlement_currency,
            decimals=dec,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=merchant_net,
            platform_delta=platform_net,
            agent_delta=agent_net,
            rider_delta=rider_net,
            tax_delta=tax_amount,
            customer_cash_delta=cust_paid,
            occurred_at=completed_at,
            recorded_at=recorded_at,
            explanation="Order completion settlement",
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        has_pending = any(x != ZERO for x in (merchant_net, agent_net, rider_net, platform_net))
        funds_stage = "PENDING" if has_pending else "RELEASED"

        for eid, amt in (
            (merchant_id, merchant_net),
            (agent_id, agent_net),
            (rider_id, rider_net),
            ("PLATFORM", platform_net),
        ):
            if eid and amt != ZERO:
                self.ledger.post_movement(
                    conn,
                    entity_id=eid,
                    currency=rule.settlement_currency,
                    decimals=dec,
                    movement_type="SETTLEMENT",
                    pending_delta=amt,
                    ref_type="ORDER",
                    ref_id=order_id,
                    occurred_at=completed_at,
                    recorded_at=recorded_at,
                )

        conn.execute(
            """
            UPDATE orders
            SET status = 'COMPLETED',
                funds_stage = ?,
                rider_id = ?,
                settlement_currency = ?,
                fx_rate_used = ?,
                rule_id_used = ?,
                settlement_delay_days = ?,
                merchant_id_at_occ = ?,
                agent_id_at_occ = ?,
                rider_tier_at_occ = ?,
                goods_net = ?,
                commission_base_gmv = ?,
                commission_charged_platform = ?,
                commission_charged_agent = ?,
                tax_amount = ?,
                tax_breakdown_json = ?,
                line_allocations_json = ?,
                splits_json = ?,
                occurred_at = ?,
                occurred_at_utc = ?,
                settled_recorded_at = ?,
                settled_recorded_at_utc = ?
            WHERE order_id = ?
            """,
            (
                funds_stage,
                rider_id,
                rule.settlement_currency,
                fmt_rate(fx, 4),
                rule.rule_id,
                delay_days,
                merchant_id,
                agent_id,
                rider_tier,
                fmt_amount(goods_net, dec),
                fmt_amount(comm_base_gmv, dec),
                fmt_amount(platform_comm, dec),
                fmt_amount(agent_comm, dec),
                fmt_amount(tax_amount, dec),
                json.dumps(tax_breakdown, ensure_ascii=False),
                json.dumps(line_allocs, ensure_ascii=False),
                json.dumps(splits, ensure_ascii=False),
                completed_at,
                completed_at_utc,
                recorded_at,
                recorded_at_utc,
                order_id,
            ),
        )

        resp = {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": rule.settlement_currency,
            "splits": splits,
        }
        conn.execute(
            """
            INSERT INTO idempotency_events(event_id, event_type, resource_id, response_json, created_at)
            VALUES (?, 'ORDER_COMPLETE', ?, ?, ?)
            """,
            (event_id, order_id, json.dumps(resp, ensure_ascii=False), recorded_at),
        )

        # 汇合乱序早于完单到达的售后退款
        pending_refs = conn.execute(
            """
            SELECT id, payload_json FROM pending_order_events
            WHERE order_id = ? AND event_type = 'REFUND'
            ORDER BY id ASC
            """,
            (order_id,),
        ).fetchall()
        if pending_refs:
            conn.execute(
                "DELETE FROM pending_order_events WHERE order_id = ? AND event_type = 'REFUND'",
                (order_id,),
            )
            for pr in pending_refs:
                self.refund_order(conn, order_id, json.loads(pr["payload_json"]))

        return 200, resp

    def cancel_order(self, conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        stage = str(payload.get("stage") or "").strip().upper()
        fault_party = str(payload.get("fault_party") or "").strip().upper()
        cancelled_at = str(payload.get("cancelled_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if (
            not event_id
            or not order_id
            or stage not in VALID_CANCEL_STAGES
            or fault_party not in VALID_FAULT_PARTIES
        ):
            return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}

        try:
            cancelled_at_utc = to_utc_key(cancelled_at)
            recorded_at_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        dup_evt = conn.execute(
            "SELECT response_json FROM idempotency_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()
        if dup_evt:
            ord_row = conn.execute(
                "SELECT status, splits_json FROM orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if ord_row and ord_row["splits_json"]:
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": ord_row["status"],
                    "splits": json.loads(ord_row["splits_json"]),
                }
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": ord_row["status"] if ord_row else "PENDING_CREATE",
            }

        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not ord_row:
            conn.execute(
                """
                INSERT OR IGNORE INTO pending_order_events(order_id, event_type, event_id, payload_json, created_at_utc)
                VALUES (?, 'CANCEL', ?, ?, ?)
                """,
                (order_id, event_id, json.dumps(payload, ensure_ascii=False), recorded_at_utc),
            )
            return 202, {
                "ok": True,
                "order_id": order_id,
                "duplicate": False,
                "status": "PENDING_CREATE",
            }

        if ord_row["status"] == "COMPLETED":
            return 409, {"ok": False, "error": "ORDER_ALREADY_COMPLETED"}
        if ord_row["status"] == "CANCELLED":
            return 200, {
                "ok": True,
                "order_id": order_id,
                "duplicate": True,
                "status": "CANCELLED",
                "splits": json.loads(ord_row["splits_json"]),
            }

        merchant_id, agent_id = self.orgs.resolve_store_ancestors(
            conn, ord_row["store_id"], at_utc=cancelled_at_utc
        )

        try:
            rule, commission_tiers, delay_days = self.rules.resolve_effective_terms(
                conn,
                ord_row["country"],
                ord_row["store_id"],
                merchant_id,
                ord_row["ordered_at_utc"],
                cancelled_at_utc,
            )
        except ValueError as exc:
            return 400, {"ok": False, "error": "RULE_NOT_FOUND", "detail": str(exc)}

        dec = rule.currency_decimals
        fx = Decimal(ord_row["fx_rate_used"]) if ord_row["fx_rate_used"] else ONE
        lines = conn.execute(
            "SELECT * FROM order_lines WHERE order_id = ? ORDER BY line_index ASC",
            (order_id,),
        ).fetchall()
        dp = json.loads(ord_row["delivery_pricing_json"])

        rider_id = ord_row["rider_id"]
        rider_tier, rider_agent, _ = self.orgs.get_rider_info(conn, rider_id, cancelled_at_utc)
        if not agent_id and rider_agent:
            agent_id = rider_agent

        zero_q = quantize_amount(ZERO, dec)
        cust_retained = zero_q
        merchant_net = zero_q
        platform_net = zero_q
        agent_net = zero_q
        rider_net = zero_q
        tax_amount = zero_q
        goods_net = zero_q
        tax_breakdown: dict[str, str] = {ln["category"]: fmt_amount(ZERO, dec) for ln in lines}

        # BEFORE_ACCEPT 取消退回优惠券与活动预算
        if stage == "BEFORE_ACCEPT":
            self.campaigns.release_order_coupons(conn, order_id)
        elif fault_party != "PLATFORM":
            keys = ord_row.keys()
            plat_sub_full = Decimal(ord_row["platform_coupon_subsidy"]) if "platform_coupon_subsidy" in keys and ord_row["platform_coupon_subsidy"] else ZERO
            agent_sub_full = Decimal(ord_row["agent_coupon_subsidy"]) if "agent_coupon_subsidy" in keys and ord_row["agent_coupon_subsidy"] else ZERO

            if fault_party == "MERCHANT":
                if stage == "RIDER_PICKED_UP":
                    rider_base = quantize_amount(Decimal(dp["rider_base_fee"]) * fx, dec)
                    rider_net = rider_base
                    merchant_net = -rider_base
            elif fault_party == "CUSTOMER":
                period = period_of(cancelled_at)
                prev_gmv = self._merchant_monthly_active_gmv(conn, merchant_id, ord_row["country"], period)

                if stage == "PREPARING":
                    ratio = Decimal("0.30")
                    goods_net, comm_base_gmv, tax_amount, tax_breakdown, _ = self._compute_goods_and_tax(
                        lines, rule, fx, ord_row["tax_charged"], ratio
                    )
                    plat_sub = quantize_amount(plat_sub_full * ratio, dec)
                    agent_sub = quantize_amount(agent_sub_full * ratio, dec)
                    cust_retained = max(ZERO, quantize_amount(goods_net + tax_amount - plat_sub - agent_sub, dec))
                    plat_comm, agent_comm = self.rules.compute_progressive_order_commission(
                        commission_tiers, prev_gmv, comm_base_gmv, dec
                    )
                    platform_net = quantize_amount(plat_comm - plat_sub, dec)
                    agent_net = quantize_amount(agent_comm - agent_sub, dec)
                    rider_net = zero_q
                    merchant_net = quantize_amount(
                        cust_retained - platform_net - agent_net - rider_net - tax_amount, dec
                    )
                elif stage == "RIDER_PICKED_UP":
                    ratio = Decimal("0.50")
                    goods_net, comm_base_gmv, tax_amount, tax_breakdown, _ = self._compute_goods_and_tax(
                        lines, rule, fx, ord_row["tax_charged"], ratio
                    )
                    plat_sub = quantize_amount(plat_sub_full * ratio, dec)
                    agent_sub = quantize_amount(agent_sub_full * ratio, dec)
                    cust_deliv = quantize_amount(Decimal(dp["customer_delivery_fee"]) * fx, dec)
                    rider_base = quantize_amount(Decimal(dp["rider_base_fee"]) * fx, dec)
                    dist_fee = quantize_amount(Decimal(dp["distance_surcharge"]) * fx, dec)
                    weather_fee = quantize_amount(Decimal(dp["weather_surcharge"]) * fx, dec)
                    night_fee = quantize_amount(Decimal(dp["night_surcharge"]) * fx, dec)
                    gold_rate = Decimal(str(rule.ext_config.get("gold_rider_bonus_rate", "0.10")))
                    gold_bonus = quantize_amount(rider_base * gold_rate, dec) if rider_tier == "GOLD" else zero_q
                    rider_net = quantize_amount(rider_base + dist_fee + weather_fee + night_fee + gold_bonus, dec)

                    cust_retained = max(
                        ZERO, quantize_amount(goods_net + tax_amount + cust_deliv - plat_sub - agent_sub, dec)
                    )
                    plat_comm, agent_comm = self.rules.compute_progressive_order_commission(
                        commission_tiers, prev_gmv, comm_base_gmv, dec
                    )
                    platform_net = quantize_amount(plat_comm + (cust_deliv - rider_net) - plat_sub, dec)
                    agent_net = quantize_amount(agent_comm - agent_sub, dec)
                    merchant_net = quantize_amount(
                        cust_retained - platform_net - agent_net - rider_net - tax_amount, dec
                    )

        splits = self._format_splits(
            dec, cust_retained, merchant_net, platform_net, agent_net, rider_net, tax_amount
        )

        self.ledger.record_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="CANCEL_SETTLEMENT",
            country=ord_row["country"],
            currency=rule.settlement_currency,
            decimals=dec,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=merchant_net,
            platform_delta=platform_net,
            agent_delta=agent_net,
            rider_delta=rider_net,
            tax_delta=tax_amount,
            customer_cash_delta=cust_retained,
            occurred_at=cancelled_at,
            recorded_at=recorded_at,
            explanation=f"Order cancellation settlement ({stage}, fault={fault_party})",
            meta={"stage": stage, "fault_party": fault_party},
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        has_pending = any(x != ZERO for x in (merchant_net, agent_net, rider_net, platform_net))
        funds_stage = "PENDING" if has_pending else "RELEASED"

        for eid, amt in (
            (merchant_id, merchant_net),
            (agent_id, agent_net),
            (rider_id, rider_net),
            ("PLATFORM", platform_net),
        ):
            if eid and amt != ZERO:
                self.ledger.post_movement(
                    conn,
                    entity_id=eid,
                    currency=rule.settlement_currency,
                    decimals=dec,
                    movement_type="CANCEL_SETTLEMENT",
                    pending_delta=amt,
                    ref_type="ORDER",
                    ref_id=order_id,
                    occurred_at=cancelled_at,
                    recorded_at=recorded_at,
                )

        conn.execute(
            """
            UPDATE orders
            SET status = 'CANCELLED',
                funds_stage = ?,
                settlement_currency = ?,
                fx_rate_used = ?,
                rule_id_used = ?,
                settlement_delay_days = ?,
                merchant_id_at_occ = ?,
                agent_id_at_occ = ?,
                rider_tier_at_occ = ?,
                goods_net = ?,
                tax_amount = ?,
                tax_breakdown_json = ?,
                splits_json = ?,
                occurred_at = ?,
                occurred_at_utc = ?,
                settled_recorded_at = ?,
                settled_recorded_at_utc = ?
            WHERE order_id = ?
            """,
            (
                funds_stage,
                rule.settlement_currency,
                fmt_rate(fx, 4),
                rule.rule_id,
                delay_days,
                merchant_id,
                agent_id,
                rider_tier,
                fmt_amount(goods_net, dec),
                fmt_amount(tax_amount, dec),
                json.dumps(tax_breakdown, ensure_ascii=False),
                json.dumps(splits, ensure_ascii=False),
                cancelled_at,
                cancelled_at_utc,
                recorded_at,
                recorded_at_utc,
                order_id,
            ),
        )

        resp = {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "CANCELLED",
            "splits": splits,
        }
        conn.execute(
            """
            INSERT INTO idempotency_events(event_id, event_type, resource_id, response_json, created_at)
            VALUES (?, 'ORDER_CANCEL', ?, ?, ?)
            """,
            (event_id, order_id, json.dumps(resp, ensure_ascii=False), recorded_at),
        )
        return 200, resp

    def _get_order_line_allocations(
        self, conn: sqlite3.Connection, ord_row: sqlite3.Row, rule: RuleSpec, fx: Decimal
    ) -> list[dict]:
        """获取订单行级分摊基线，兼容 Round 1 未存 line_allocations_json 的老订单。"""
        if ord_row["line_allocations_json"]:
            return json.loads(ord_row["line_allocations_json"])
        lines = conn.execute(
            "SELECT * FROM order_lines WHERE order_id = ? ORDER BY line_index ASC",
            (ord_row["order_id"],),
        ).fetchall()
        _, _, _, _, line_allocs = self._compute_goods_and_tax(
            lines, rule, fx, ord_row["tax_charged"], ONE
        )
        return line_allocs

    def refund_order(self, conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        refund_id = str(payload.get("refund_id") or "").strip()
        reason = str(payload.get("reason") or "").strip().upper()
        refunded_at = str(payload.get("refunded_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not event_id or not refund_id or not order_id or reason not in VALID_REFUND_REASONS:
            return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}

        try:
            explicit_fx = payload.get("fx_rate")
            ref_fx = to_decimal(explicit_fx, "fx_rate") if explicit_fx is not None else None
            if ref_fx is not None and ref_fx <= ZERO:
                return 400, {"ok": False, "error": "INVALID_FX_RATE"}
            total_req_raw = to_non_negative_decimal(payload.get("total_refund_to_customer"), "total_refund_to_customer")
            deliv_req_raw = to_non_negative_decimal(payload.get("refund_delivery_amount", "0"), "refund_delivery_amount")
            items_req_raw = (
                to_non_negative_decimal(payload["refund_items_amount"], "refund_items_amount")
                if payload.get("refund_items_amount") is not None
                else None
            )
            tax_req_raw = (
                to_non_negative_decimal(payload["refund_tax_amount"], "refund_tax_amount")
                if payload.get("refund_tax_amount") is not None
                else None
            )
            refunded_at_utc = to_utc_key(refunded_at)
            recorded_at_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_REFUND_FIELD", "detail": str(exc)}

        dup_ref = conn.execute(
            "SELECT refund_id, order_id, status FROM order_refunds WHERE refund_id = ? OR event_id = ?",
            (refund_id, event_id),
        ).fetchone()
        if dup_ref:
            return 200, {
                "ok": True,
                "refund_id": dup_ref["refund_id"],
                "order_id": dup_ref["order_id"],
                "duplicate": True,
                "status": dup_ref["status"],
            }
        dup_evt = conn.execute("SELECT resource_id FROM idempotency_events WHERE event_id = ?", (event_id,)).fetchone()
        if dup_evt:
            return 200, {
                "ok": True,
                "refund_id": refund_id,
                "order_id": order_id,
                "duplicate": True,
                "status": "APPLIED",
            }

        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not ord_row or ord_row["status"] == "CREATED":
            conn.execute(
                """
                INSERT OR IGNORE INTO pending_order_events(order_id, event_type, event_id, payload_json, created_at_utc)
                VALUES (?, 'REFUND', ?, ?, ?)
                """,
                (order_id, event_id, json.dumps(payload, ensure_ascii=False), recorded_at_utc),
            )
            return 202, {
                "ok": True,
                "refund_id": refund_id,
                "order_id": order_id,
                "duplicate": False,
                "status": "PENDING_ORDER",
            }

        if ord_row["status"] != "COMPLETED":
            return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

        rule = self.rules.get_rule_by_id(conn, ord_row["rule_id_used"])
        if not rule:
            rule = self.rules.resolve_active_rule(conn, ord_row["country"], ord_row["ordered_at_utc"])
        dec = rule.currency_decimals
        orig_fx = Decimal(ord_row["fx_rate_used"]) if ord_row["fx_rate_used"] else ONE
        if ref_fx is None:
            ref_fx = orig_fx

        splits = json.loads(ord_row["splits_json"])
        orig_cust_paid = Decimal(splits["customer_paid"])
        orig_merch_net = Decimal(splits["merchant_net"])
        orig_plat_net = Decimal(splits["platform_net"])
        orig_agent_net = Decimal(splits["agent_net"])
        orig_rider_net = Decimal(splits["rider_net"])
        orig_tax = Decimal(splits["tax_amount"])

        dp = json.loads(ord_row["delivery_pricing_json"])
        orig_cust_deliv = quantize_amount(Decimal(dp["customer_delivery_fee"]) * orig_fx, dec)
        orig_cust_items = max(ZERO, orig_cust_paid - orig_cust_deliv)

        total_refund = quantize_amount(total_req_raw * ref_fx, dec)
        deliv_refund = quantize_amount(deliv_req_raw * ref_fx, dec)

        # 读取累计已退记录
        prev_refs = conn.execute(
            "SELECT * FROM order_refunds WHERE order_id = ? AND status = 'APPLIED' ORDER BY seq ASC",
            (order_id,),
        ).fetchall()
        prev_cust_ref = sum((Decimal(r["total_refund_to_customer"]) for r in prev_refs), ZERO)
        prev_deliv_ref = sum((Decimal(r["refund_delivery_amount"]) for r in prev_refs), ZERO)
        prev_items_ref = sum((Decimal(r["refund_items_amount"]) for r in prev_refs), ZERO)
        prev_tax_ref = sum((Decimal(r["refund_tax_amount"]) for r in prev_refs), ZERO)
        prev_merch_delta = sum((Decimal(r["merchant_delta"]) for r in prev_refs), ZERO)
        prev_plat_delta = sum((Decimal(r["platform_delta"]) for r in prev_refs), ZERO)
        prev_agent_delta = sum((Decimal(r["agent_delta"]) for r in prev_refs), ZERO)
        prev_rider_delta = sum((Decimal(r["rider_delta"]) for r in prev_refs), ZERO)
        prev_tax_delta = sum((Decimal(r["tax_delta"]) for r in prev_refs), ZERO)
        prev_comm_base_rev = sum((Decimal(r["comm_base_reversed"]) for r in prev_refs), ZERO)
        prev_comm_plat_rev = sum((Decimal(r["comm_plat_reversed"]) for r in prev_refs), ZERO)
        prev_comm_agent_rev = sum((Decimal(r["comm_agent_reversed"]) for r in prev_refs), ZERO)

        if prev_cust_ref + total_refund > orig_cust_paid:
            return 409, {"ok": False, "error": "OVER_REFUND_EXCEEDS_CUSTOMER_PAID"}
        if prev_deliv_ref + deliv_refund > orig_cust_deliv:
            return 409, {"ok": False, "error": "OVER_REFUND_EXCEEDS_DELIVERY_FEE"}

        line_allocs = self._get_order_line_allocations(conn, ord_row, rule, orig_fx)
        line_rows = conn.execute(
            "SELECT * FROM order_lines WHERE order_id = ? ORDER BY line_index ASC",
            (order_id,),
        ).fetchall()
        prev_line_refunded = {
            ln["line_id"]: Decimal(ln["refunded_amount"]) if "refunded_amount" in ln.keys() and ln["refunded_amount"] else ZERO
            for ln in line_rows
        }

        line_refunds_req = payload.get("line_refunds") or []
        items_gross_refund = quantize_amount(total_refund - deliv_refund, dec)
        if items_gross_refund < ZERO:
            return 400, {"ok": False, "error": "INVALID_REFUND_BREAKDOWN"}

        alloc_by_lid = {la["line_id"]: la for la in line_allocs}
        cur_line_refunds: dict[str, Decimal] = {la["line_id"]: quantize_amount(ZERO, dec) for la in line_allocs}

        if line_refunds_req:
            sum_lr = ZERO
            for lr in line_refunds_req:
                lid = str(lr.get("line_id") or "").strip()
                if lid not in alloc_by_lid:
                    return 400, {"ok": False, "error": f"UNKNOWN_LINE_ID:{lid}"}
                try:
                    ramt = quantize_amount(to_non_negative_decimal(lr.get("refund_amount"), "refund_amount") * ref_fx, dec)
                except ValidationError as exc:
                    return 400, {"ok": False, "error": "INVALID_LINE_REFUND", "detail": str(exc)}
                max_avail = Decimal(alloc_by_lid[lid]["cust_paid_gross"]) - prev_line_refunded.get(lid, ZERO)
                if ramt > max_avail:
                    return 409, {"ok": False, "error": f"OVER_REFUND_LINE:{lid}"}
                cur_line_refunds[lid] += ramt
                sum_lr += ramt
            # 若未传入 refund_tax_amount 且 EXCLUSIVE 模式总退额包含税差，也允许 total_refund >= sum_lr
            if items_gross_refund == ZERO and sum_lr > ZERO:
                items_gross_refund = sum_lr
        else:
            target_items_amt = (
                quantize_amount(items_req_raw * ref_fx, dec)
                if items_req_raw is not None and tax_req_raw is None
                else items_gross_refund
            )
            rem_weights = [
                max(ZERO, Decimal(la["cust_paid_gross"]) - prev_line_refunded.get(la["line_id"], ZERO))
                for la in line_allocs
            ]
            if target_items_amt > sum(rem_weights, ZERO):
                return 409, {"ok": False, "error": "OVER_REFUND_EXCEEDS_ITEMS"}
            shares = allocate_proportional(target_items_amt, rem_weights, dec)
            for la, sh in zip(line_allocs, shares):
                cur_line_refunds[la["line_id"]] = sh

        if prev_items_ref + items_gross_refund > orig_cust_items:
            return 409, {"ok": False, "error": "OVER_REFUND_EXCEEDS_ITEMS"}

        # 累计-已退零尾差轧差法
        cum_cust_ref = prev_cust_ref + total_refund
        cum_deliv_ref = prev_deliv_ref + deliv_refund
        cum_items_ref = prev_items_ref + items_gross_refund
        zero_q = quantize_amount(ZERO, dec)

        # 还原订单原佣金（兼容 Round 1 老订单）
        orig_comm_base = (
            Decimal(ord_row["commission_base_gmv"])
            if "commission_base_gmv" in ord_row.keys() and ord_row["commission_base_gmv"] is not None
            else Decimal(ord_row["goods_net"] or "0")
        )
        if "commission_charged_platform" in ord_row.keys() and ord_row["commission_charged_platform"] is not None:
            orig_comm_plat = Decimal(ord_row["commission_charged_platform"])
        else:
            orig_comm_plat = orig_plat_net - (orig_cust_deliv - orig_rider_net)
        if "commission_charged_agent" in ord_row.keys() and ord_row["commission_charged_agent"] is not None:
            orig_comm_agent = Decimal(ord_row["commission_charged_agent"])
        else:
            orig_comm_agent = orig_agent_net

        if reason == "GOODWILL":
            # 平台关怀赔付：商家、代理、骑手、税均不动，平台全额承担
            merch_delta = zero_q
            agent_delta = zero_q
            rider_delta = zero_q
            tax_delta = zero_q
            plat_delta = -total_refund
            new_comm_base_rev = zero_q
            new_comm_plat_rev = zero_q
            new_comm_agent_rev = zero_q
            items_net_refund_this = zero_q
        else:
            # 计算累计应退税额（在累计退满时精确等于 orig_tax）
            if cum_items_ref == orig_cust_items:
                cum_tax_ref = orig_tax
            elif tax_req_raw is not None:
                cum_tax_ref = min(orig_tax, prev_tax_ref + quantize_amount(tax_req_raw * ref_fx, dec))
            elif orig_cust_items > ZERO:
                # 结合每行累计退额与原税占比精准剥离税额
                cum_tax_calc = ZERO
                for la in line_allocs:
                    lid = la["line_id"]
                    line_cum_ref = prev_line_refunded.get(lid, ZERO) + cur_line_refunds.get(lid, ZERO)
                    line_paid = Decimal(la["cust_paid_gross"])
                    line_tax = Decimal(la["tax"])
                    if line_paid > ZERO:
                        cum_tax_calc += quantize_amount(line_tax * (line_cum_ref / line_paid), dec)
                cum_tax_ref = min(orig_tax, cum_tax_calc)
            else:
                cum_tax_ref = zero_q

            tax_delta = -(cum_tax_ref - prev_tax_ref)
            items_net_refund_this = items_gross_refund + tax_delta  # items_gross - tax_refunded

            # 计算累计应冲减佣金基数、平台佣金与代理佣金
            if cum_items_ref == orig_cust_items:
                cum_comm_base_target = orig_comm_base
                cum_comm_plat_target = orig_comm_plat
                cum_comm_agent_target = orig_comm_agent
            elif orig_cust_items > ZERO:
                ratio_items = cum_items_ref / orig_cust_items
                cum_comm_base_target = quantize_amount(orig_comm_base * ratio_items, dec)
                cum_comm_plat_target = quantize_amount(orig_comm_plat * ratio_items, dec)
                cum_comm_agent_target = quantize_amount(orig_comm_agent * ratio_items, dec)
            else:
                cum_comm_base_target = zero_q
                cum_comm_plat_target = zero_q
                cum_comm_agent_target = zero_q

            new_comm_base_rev = cum_comm_base_target - prev_comm_base_rev
            new_comm_plat_rev = cum_comm_plat_target - prev_comm_plat_rev
            new_comm_agent_rev = cum_comm_agent_target - prev_comm_agent_rev

            if reason == "ORDER_ABORTED":
                # 履约中止退单：按累计比例轧差回冲，退满100%时五方精确归零
                if cum_cust_ref == orig_cust_paid:
                    cum_rider_target = orig_rider_net
                    cum_plat_target = orig_plat_net
                    cum_agent_target = orig_agent_net
                    cum_merch_target = orig_merch_net
                    cum_tax_target = orig_tax
                    tax_delta = -(cum_tax_target - (-prev_tax_delta))
                else:
                    r_deliv = (cum_deliv_ref / orig_cust_deliv) if orig_cust_deliv > ZERO else ZERO
                    cum_rider_target = quantize_amount(orig_rider_net * r_deliv, dec)
                    cum_plat_deliv_target = quantize_amount((orig_cust_deliv - orig_rider_net) * r_deliv, dec)
                    # 若有平台/代理券补贴，按总退款比例一并回冲
                    plat_sub_full = Decimal(ord_row["platform_coupon_subsidy"] or "0") if "platform_coupon_subsidy" in ord_row.keys() else ZERO
                    agent_sub_full = Decimal(ord_row["agent_coupon_subsidy"] or "0") if "agent_coupon_subsidy" in ord_row.keys() else ZERO
                    r_items = (cum_items_ref / orig_cust_items) if orig_cust_items > ZERO else ZERO
                    cum_plat_sub_rev = quantize_amount(plat_sub_full * r_items, dec)
                    cum_agent_sub_rev = quantize_amount(agent_sub_full * r_items, dec)

                    cum_plat_target = cum_comm_plat_target + cum_plat_deliv_target - cum_plat_sub_rev
                    cum_agent_target = cum_comm_agent_target - cum_agent_sub_rev
                    cum_merch_target = (
                        cum_cust_ref - cum_plat_target - cum_agent_target - cum_rider_target - cum_tax_ref
                    )

                rider_delta = -(cum_rider_target - (-prev_rider_delta))
                plat_delta = -(cum_plat_target - (-prev_plat_delta))
                agent_delta = -(cum_agent_target - (-prev_agent_delta))
                merch_delta = quantize_amount(-total_refund - plat_delta - agent_delta - rider_delta - tax_delta, dec)
            else:
                # 商家餐损/漏发/超时（FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY）：
                # 骑手一分不扣；退还的配送费窟窿也由责任商家承担
                rider_delta = zero_q
                plat_sub_full = Decimal(ord_row["platform_coupon_subsidy"] or "0") if "platform_coupon_subsidy" in ord_row.keys() else ZERO
                agent_sub_full = Decimal(ord_row["agent_coupon_subsidy"] or "0") if "agent_coupon_subsidy" in ord_row.keys() else ZERO
                r_items = (cum_items_ref / orig_cust_items) if orig_cust_items > ZERO else ZERO
                cum_plat_sub_rev = quantize_amount(plat_sub_full * r_items, dec)
                cum_agent_sub_rev = quantize_amount(agent_sub_full * r_items, dec)

                cum_plat_target = cum_comm_plat_target - cum_plat_sub_rev
                cum_agent_target = cum_comm_agent_target - cum_agent_sub_rev
                plat_delta = -(cum_plat_target - (-prev_plat_delta))
                agent_delta = -(cum_agent_target - (-prev_agent_delta))
                merch_delta = quantize_amount(-total_refund - plat_delta - agent_delta - rider_delta - tax_delta, dec)

        merchant_id, agent_id = self.orgs.resolve_liability_parties(
            conn,
            ord_row["store_id"],
            ord_row["merchant_id_at_occ"],
            ord_row["agent_id_at_occ"],
            refunded_at_utc,
        )
        rider_id = ord_row["rider_id"]
        ccy = ord_row["settlement_currency"]

        self.ledger.record_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="ORDER_REFUND",
            country=ord_row["country"],
            currency=ccy,
            decimals=dec,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=merch_delta,
            platform_delta=plat_delta,
            agent_delta=agent_delta,
            rider_delta=rider_delta,
            tax_delta=tax_delta,
            customer_cash_delta=-total_refund,
            occurred_at=refunded_at,
            recorded_at=recorded_at,
            explanation=f"Order refund {refund_id} ({reason})",
            meta={"refund_id": refund_id, "reason": reason},
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        is_pending = ord_row["funds_stage"] == "PENDING"
        for eid, amt in (
            (merchant_id, merch_delta),
            (agent_id, agent_delta),
            (rider_id, rider_delta),
            ("PLATFORM", plat_delta),
        ):
            if eid and amt != ZERO:
                self.ledger.post_movement(
                    conn,
                    entity_id=eid,
                    currency=ccy,
                    decimals=dec,
                    movement_type="ORDER_REFUND",
                    pending_delta=amt if is_pending else ZERO,
                    settled_delta=ZERO if is_pending else amt,
                    ref_type="ORDER",
                    ref_id=order_id,
                    occurred_at=refunded_at,
                    recorded_at=recorded_at,
                )

        # 更新各商品行累计退款额与订单累计退款字段
        for lid, add_amt in cur_line_refunds.items():
            if add_amt > ZERO:
                new_val = prev_line_refunded.get(lid, ZERO) + add_amt
                conn.execute(
                    "UPDATE order_lines SET refunded_amount = ? WHERE order_id = ? AND line_id = ?",
                    (fmt_amount(new_val, dec), order_id, lid),
                )

        conn.execute(
            """
            UPDATE orders
            SET refunded_items_total = ?,
                refunded_delivery_total = ?,
                refunded_tax_total = ?,
                refunded_customer_total = ?
            WHERE order_id = ?
            """,
            (
                fmt_amount(cum_items_ref, dec),
                fmt_amount(cum_deliv_ref, dec),
                fmt_amount(-prev_tax_delta - tax_delta, dec),
                fmt_amount(cum_cust_ref, dec),
                order_id,
            ),
        )

        conn.execute(
            """
            INSERT INTO order_refunds(
                refund_id, event_id, order_id, reason, line_refunds_json,
                refund_items_amount, refund_delivery_amount, refund_tax_amount, total_refund_to_customer,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
                comm_base_reversed, comm_plat_reversed, comm_agent_reversed,
                status, refunded_at, refunded_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?)
            """,
            (
                refund_id,
                event_id,
                order_id,
                reason,
                json.dumps(line_refunds_req, ensure_ascii=False),
                fmt_amount(items_gross_refund, dec),
                fmt_amount(deliv_refund, dec),
                fmt_amount(-tax_delta, dec),
                fmt_amount(total_refund, dec),
                fmt_amount(merch_delta, dec),
                fmt_amount(plat_delta, dec),
                fmt_amount(agent_delta, dec),
                fmt_amount(rider_delta, dec),
                fmt_amount(tax_delta, dec),
                fmt_amount(new_comm_base_rev, dec),
                fmt_amount(new_comm_plat_rev, dec),
                fmt_amount(new_comm_agent_rev, dec),
                refunded_at,
                refunded_at_utc,
                recorded_at,
                recorded_at_utc,
            ),
        )

        conn.execute(
            """
            INSERT INTO idempotency_events(event_id, event_type, resource_id, response_json, created_at)
            VALUES (?, 'ORDER_REFUND', ?, '{}', ?)
            """,
            (event_id, refund_id, recorded_at),
        )

        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "APPLIED",
        }

    def get_order_refunds(
        self, conn: sqlite3.Connection, order_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not ord_row or (as_of_utc and ord_row["recorded_at_utc"] > as_of_utc):
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

        if not self.orgs.authorize_order_access(
            conn,
            ord_row["store_id"],
            ord_row["merchant_id_at_occ"],
            ord_row["agent_id_at_occ"],
            ord_row["rider_id"],
        ):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        clauses = ["order_id = ?", "status = 'APPLIED'"]
        params: list[str] = [order_id]
        if as_of_utc:
            clauses.append("recorded_at_utc <= ?")
            params.append(as_of_utc)

        rows = conn.execute(
            f"SELECT * FROM order_refunds WHERE {' AND '.join(clauses)} ORDER BY seq ASC",
            params,
        ).fetchall()

        ccy = ord_row["settlement_currency"] or ord_row["order_currency"]
        dec = self.rules.get_currency_decimals(conn, ccy)
        total = sum((Decimal(r["total_refund_to_customer"]) for r in rows), ZERO)

        return 200, {
            "ok": True,
            "order_id": order_id,
            "refund_count": len(rows),
            "refunded_total": fmt_amount(total, dec),
            "refunds": [
                {
                    "refund_id": r["refund_id"],
                    "reason": r["reason"],
                    "total_refund_to_customer": r["total_refund_to_customer"],
                    "status": r["status"],
                    "refunded_at": r["refunded_at"],
                }
                for r in rows
            ],
        }

    def adjust_delivery(self, conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = str(payload.get("adjustment_id") or "").strip()
        reason = payload.get("reason")
        occurred_at = str(payload.get("occurred_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not adjustment_id or not order_id:
            return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_PAYLOAD"}

        try:
            extra = to_non_negative_decimal(payload.get("extra_rider_payout"), "extra_rider_payout")
            p_ratio = to_non_negative_decimal(payload.get("platform_share_ratio", "1"), "platform_share_ratio")
            a_ratio = to_non_negative_decimal(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
            if p_ratio + a_ratio != ONE:
                return 400, {"ok": False, "error": "INVALID_SHARE_RATIOS"}
            occ_utc = to_utc_key(occurred_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_FIELD", "detail": str(exc)}

        existing = conn.execute(
            "SELECT adjustment_id, order_id FROM delivery_adjustments WHERE adjustment_id = ?",
            (adjustment_id,),
        ).fetchone()
        if existing:
            return 200, {"ok": True, "adjustment_id": existing["adjustment_id"], "order_id": existing["order_id"]}

        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not ord_row:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
        if ord_row["status"] != "COMPLETED":
            return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

        ccy = ord_row["settlement_currency"]
        dec = self.rules.get_currency_decimals(conn, ccy)
        extra_q = quantize_amount(extra, dec)
        plat_share = quantize_amount(extra_q * p_ratio, dec)
        agent_share = quantize_amount(extra_q - plat_share, dec)
        zero_q = quantize_amount(ZERO, dec)

        self.ledger.record_ledger_entry(
            conn,
            order_id=order_id,
            entry_type="DELIVERY_ADJUSTMENT",
            country=ord_row["country"],
            currency=ccy,
            decimals=dec,
            merchant_id=ord_row["merchant_id_at_occ"],
            agent_id=ord_row["agent_id_at_occ"],
            rider_id=ord_row["rider_id"],
            merchant_delta=zero_q,
            platform_delta=-plat_share,
            agent_delta=-agent_share,
            rider_delta=extra_q,
            tax_delta=zero_q,
            customer_cash_delta=zero_q,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Delivery payout adjustment {adjustment_id}: {reason or ''}",
            meta={"adjustment_id": adjustment_id},
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        is_pending = ord_row["funds_stage"] == "PENDING"
        for eid, amt in (
            (ord_row["rider_id"], extra_q),
            ("PLATFORM", -plat_share),
            (ord_row["agent_id_at_occ"], -agent_share),
        ):
            if eid and amt != ZERO:
                self.ledger.post_movement(
                    conn,
                    entity_id=eid,
                    currency=ccy,
                    decimals=dec,
                    movement_type="DELIVERY_ADJUSTMENT",
                    pending_delta=amt if is_pending else ZERO,
                    settled_delta=ZERO if is_pending else amt,
                    ref_type="ORDER",
                    ref_id=order_id,
                    occurred_at=occurred_at,
                    recorded_at=recorded_at,
                )

        conn.execute(
            """
            INSERT INTO delivery_adjustments(
                adjustment_id, order_id, extra_rider_payout, platform_share, agent_share,
                reason, occurred_at, occurred_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                adjustment_id,
                order_id,
                fmt_amount(extra_q, dec),
                fmt_amount(plat_share, dec),
                fmt_amount(agent_share, dec),
                reason,
                occurred_at,
                occ_utc,
                recorded_at,
                rec_utc,
            ),
        )
        return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}

    def explain_order(
        self, conn: sqlite3.Connection, order_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not ord_row:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

        if as_of_utc and ord_row["recorded_at_utc"] > as_of_utc:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

        if not self.orgs.authorize_order_access(
            conn,
            ord_row["store_id"],
            ord_row["merchant_id_at_occ"],
            ord_row["agent_id_at_occ"],
            ord_row["rider_id"],
        ):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        cur_merchant, cur_agent = self.orgs.resolve_store_ancestors(
            conn, ord_row["store_id"], as_of_utc=as_of_utc
        )

        ledger_clauses = ["order_id = ?"]
        ledger_params: list[str] = [order_id]
        if as_of_utc is not None:
            ledger_clauses.append("recorded_at_utc <= ?")
            ledger_params.append(as_of_utc)

        ledger_rows = conn.execute(
            f"""
            SELECT * FROM ledger_entries
            WHERE {' AND '.join(ledger_clauses)}
            ORDER BY seq ASC
            """,
            ledger_params,
        ).fetchall()

        status = ord_row["status"]
        funds_stage = ord_row["funds_stage"]
        settlement_currency = ord_row["settlement_currency"] or ord_row["order_currency"]
        dec = self.rules.get_currency_decimals(conn, settlement_currency)
        tax_breakdown = json.loads(ord_row["tax_breakdown_json"]) if ord_row["tax_breakdown_json"] else {}

        if as_of_utc is not None:
            settled_rec = ord_row["settled_recorded_at_utc"]
            if settled_rec and settled_rec > as_of_utc:
                status = "CREATED"
                funds_stage = "NONE"
            elif funds_stage == "RELEASED":
                rel_rec = ord_row["release_recorded_at_utc"]
                if rel_rec and rel_rec > as_of_utc:
                    funds_stage = "PENDING"

        if ledger_rows:
            sum_cust = sum((Decimal(r["customer_cash_delta"]) for r in ledger_rows), ZERO)
            sum_merch = sum((Decimal(r["merchant_delta"]) for r in ledger_rows), ZERO)
            sum_plat = sum((Decimal(r["platform_delta"]) for r in ledger_rows), ZERO)
            sum_agent = sum((Decimal(r["agent_delta"]) for r in ledger_rows), ZERO)
            sum_rider = sum((Decimal(r["rider_delta"]) for r in ledger_rows), ZERO)
            sum_tax = sum((Decimal(r["tax_delta"]) for r in ledger_rows), ZERO)
            net_splits = self._format_splits(
                dec, sum_cust, sum_merch, sum_plat, sum_agent, sum_rider, sum_tax
            )
        else:
            zero_q = quantize_amount(ZERO, dec)
            net_splits = self._format_splits(dec, zero_q, zero_q, zero_q, zero_q, zero_q, zero_q)

        entries_out = [
            {
                "entry_id": r["entry_id"],
                "order_id": r["order_id"],
                "entry_type": r["entry_type"],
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
                "explanation": r["explanation"],
            }
            for r in ledger_rows
        ]

        return 200, {
            "ok": True,
            "order_id": order_id,
            "status": status,
            "funds_stage": funds_stage,
            "as_of": as_of if as_of else None,
            "settlement_currency": settlement_currency,
            "fx_rate_used": ord_row["fx_rate_used"] or "1.0000",
            "rule_id_used": ord_row["rule_id_used"],
            "attribution": {
                "store_id": ord_row["store_id"],
                "merchant_id_at_occurrence": ord_row["merchant_id_at_occ"],
                "agent_id_at_occurrence": ord_row["agent_id_at_occ"],
                "current_merchant_id": cur_merchant,
                "current_agent_id": cur_agent,
            },
            "tax_breakdown": tax_breakdown,
            "net_splits": net_splits,
            "ledger_entries": entries_out,
        }
