# -*- coding: utf-8 -*-
"""订单两阶段生命周期、乱序事件暂存汇合、三方联合补贴券核销、多次部分售后退款与账本解释服务（#07–#09, #12, #17–#19）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from account_service import AccountService
from db import DatabaseManager, get_actor_id
from org_service import OrgRuleService
from settlement_engine import calculate_order_settlement
from utils import (
    extract_period,
    fmt_amt,
    iso_le,
    maybe_trigger_named_fault,
    parse_iso_dt,
    quantize_amt,
    to_dec,
)

VALID_CANCEL_STAGES = ("BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP")
VALID_FAULT_PARTIES = ("CUSTOMER", "MERCHANT", "PLATFORM")
VALID_REFUND_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")


class OrderService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgRuleService,
        account_service: AccountService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.account_service = account_service

    def _validate_create_payload(self, payload: dict[str, Any]) -> tuple[bool, str]:
        order_id = str(payload.get("order_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        store_id = str(payload.get("store_id") or "").strip()
        order_currency = str(payload.get("order_currency") or "").strip().upper()
        ordered_at = str(payload.get("ordered_at") or "").strip()
        lines = payload.get("lines")

        if not order_id or not country or not store_id or not order_currency or not ordered_at:
            return False, "MISSING_REQUIRED_ORDER_FIELDS"
        if not isinstance(lines, list) or len(lines) == 0:
            return False, "EMPTY_ORDER_LINES"

        try:
            parse_iso_dt(ordered_at)
            rec_at = str(payload.get("recorded_at") or ordered_at).strip()
            parse_iso_dt(rec_at)
        except Exception:
            return False, "INVALID_TIMESTAMP"

        try:
            for line in lines:
                if not isinstance(line, dict):
                    return False, "INVALID_LINE_ITEM"
                up = to_dec(line.get("unit_price"))
                qty = int(line.get("qty", 0))
                if up is None or up < Decimal("0") or qty <= 0:
                    return False, "INVALID_LINE_AMOUNT_OR_QTY"

            cp = to_dec(payload.get("customer_paid"))
            if cp is None or cp < Decimal("0"):
                return False, "INVALID_CUSTOMER_PAID"

            tc = to_dec(payload.get("tax_charged"), allow_none=True)
            if tc is not None and tc < Decimal("0"):
                return False, "INVALID_TAX_CHARGED"

            fx = to_dec(payload.get("fx_rate"), allow_none=True)
            if fx is not None and fx <= Decimal("0"):
                return False, "INVALID_FX_RATE"

            dp = payload.get("delivery_pricing") or {}
            if not isinstance(dp, dict):
                return False, "INVALID_DELIVERY_PRICING"
            for k in (
                "customer_delivery_fee",
                "rider_base_fee",
                "distance_surcharge",
                "weather_surcharge",
                "night_surcharge",
            ):
                if dp.get(k) is not None:
                    v = to_dec(dp.get(k))
                    if v is None or v < Decimal("0"):
                        return False, f"INVALID_{k.upper()}"
        except Exception:
            return False, "INVALID_NUMERIC_VALUE"

        return True, ""

    def _resolve_and_reserve_coupons(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        order_currency: str,
        fx_rate: str | None,
        lines: list[dict[str, Any]],
        raw_coupons: list[dict[str, Any]],
        ordered_at: str,
        recorded_at: str,
    ) -> tuple[int, str, list[dict[str, Any]]]:
        if not raw_coupons:
            return 200, "", []

        decimals = self.org_service.get_currency_decimals(conn, order_currency)
        zero = quantize_amt(Decimal("0"), decimals)
        fx = to_dec(fx_rate) if (fx_rate is not None and str(fx_rate).strip() != "") else Decimal("1")
        assert fx is not None

        cat_subtotals: dict[str, Decimal] = {}
        for line in lines:
            cat = str(line.get("category") or "DEFAULT").strip()
            up = to_dec(line.get("unit_price", "0")) or Decimal("0")
            qty = Decimal(int(line.get("qty", 1)))
            cat_subtotals[cat] = quantize_amt(cat_subtotals.get(cat, zero) + quantize_amt(up * qty, decimals), decimals)
        total_items_amt = sum(cat_subtotals.values(), zero)

        resolved_list: list[dict[str, Any]] = []
        seen_coupon_ids_in_order: set[str] = set()

        for cpn_in in raw_coupons:
            if not isinstance(cpn_in, dict):
                return 400, "INVALID_COUPON_OBJECT", []

            coupon_id = str(cpn_in.get("coupon_id") or "").strip() or None
            if coupon_id:
                if coupon_id in seen_coupon_ids_in_order:
                    return 409, "DUPLICATE_COUPON_IN_ORDER", []
                seen_coupon_ids_in_order.add(coupon_id)

            campaign_id = str(cpn_in.get("campaign_id") or "").strip() or None
            disc_raw = cpn_in.get("discount_amount")
            p_ratio_raw = cpn_in.get("platform_ratio")
            a_ratio_raw = cpn_in.get("agent_ratio")
            m_ratio_raw = cpn_in.get("merchant_ratio")
            allowed_cats = cpn_in.get("allowed_categories")

            bound_row = None
            if coupon_id:
                bound_row = conn.execute(
                    "SELECT * FROM coupons WHERE coupon_id = ?",
                    (coupon_id,),
                ).fetchone()
                if bound_row:
                    if bound_row["status"] == "USED" and bound_row["used_order_id"] != order_id:
                        return 409, "COUPON_ALREADY_USED", []
                    exp = bound_row["expires_at"]
                    if exp and not iso_le(ordered_at, exp):
                        return 409, "COUPON_EXPIRED", []
                    if not campaign_id:
                        campaign_id = bound_row["campaign_id"]
                    if disc_raw is None:
                        disc_raw = bound_row["discount_amount"]
                else:
                    used_inline = conn.execute(
                        "SELECT order_id FROM campaign_usages WHERE coupon_id = ? AND status = 'ACTIVE' AND order_id != ?",
                        (coupon_id, order_id),
                    ).fetchone()
                    if used_inline:
                        return 409, "COUPON_ALREADY_USED", []

            camp_row = None
            if campaign_id:
                camp_row = conn.execute(
                    "SELECT * FROM campaigns WHERE campaign_id = ?",
                    (campaign_id,),
                ).fetchone()
                if not camp_row:
                    return 404, "CAMPAIGN_NOT_FOUND", []
                if not iso_le(camp_row["effective_from"], ordered_at):
                    return 409, "CAMPAIGN_NOT_YET_EFFECTIVE", []
                if camp_row["effective_to"] and not iso_le(ordered_at, camp_row["effective_to"]):
                    return 409, "CAMPAIGN_EXPIRED", []

                if p_ratio_raw is None:
                    p_ratio_raw = camp_row["platform_ratio"]
                if a_ratio_raw is None:
                    a_ratio_raw = camp_row["agent_ratio"]
                if m_ratio_raw is None:
                    m_ratio_raw = camp_row["merchant_ratio"]
                if allowed_cats is None:
                    allowed_cats = json.loads(camp_row["allowed_categories_json"] or "[]")

            try:
                disc_dec = to_dec(disc_raw)
                p_ratio = to_dec(p_ratio_raw if p_ratio_raw is not None else "0.00")
                a_ratio = to_dec(a_ratio_raw if a_ratio_raw is not None else "0.00")
                m_ratio = to_dec(m_ratio_raw if m_ratio_raw is not None else "1.00")
                if (
                    disc_dec is None or disc_dec <= Decimal("0")
                    or p_ratio is None or p_ratio < Decimal("0")
                    or a_ratio is None or a_ratio < Decimal("0")
                    or m_ratio is None or m_ratio < Decimal("0")
                ):
                    return 400, "INVALID_COUPON_AMOUNT_OR_RATIO", []
                if quantize_amt(p_ratio + a_ratio + m_ratio, 6) != Decimal("1.000000"):
                    return 400, "COUPON_RATIOS_MUST_SUM_TO_ONE", []
            except Exception:
                return 400, "INVALID_COUPON_NUMBERS", []

            allowed_cats = list(allowed_cats or [])
            if allowed_cats:
                elig_amt = sum((cat_subtotals.get(c, zero) for c in allowed_cats), zero)
                if elig_amt <= zero:
                    return 409, "COUPON_CATEGORY_NOT_ELIGIBLE", []
            else:
                elig_amt = total_items_amt

            if camp_row:
                min_ord = to_dec(camp_row["min_order_amount"] or "0") or zero
                if total_items_amt < min_ord:
                    return 409, "CAMPAIGN_MIN_ORDER_NOT_MET", []

            if disc_dec > elig_amt:
                return 409, "COUPON_DISCOUNT_EXCEEDS_ELIGIBLE_ITEMS", []

            camp_ccy = camp_row["currency"] if camp_row else order_currency
            camp_dec = self.org_service.get_currency_decimals(conn, camp_ccy)
            disc_settled = quantize_amt(disc_dec * (fx if camp_ccy != order_currency else Decimal("1")), camp_dec)
            p_sub = quantize_amt(disc_settled * p_ratio, camp_dec)
            a_sub = quantize_amt(disc_settled * a_ratio, camp_dec)
            m_disc = quantize_amt(disc_settled - p_sub - a_sub, camp_dec)
            subsidy_consumed = quantize_amt(p_sub + a_sub, camp_dec)

            if camp_row:
                cur_used = quantize_amt(to_dec(camp_row["budget_used"]) or Decimal("0"), camp_dec)
                cap = quantize_amt(to_dec(camp_row["budget_cap"]) or Decimal("0"), camp_dec)
                if cur_used + subsidy_consumed > cap:
                    return 409, "CAMPAIGN_BUDGET_EXCEEDED", []
                new_used = quantize_amt(cur_used + subsidy_consumed, camp_dec)
                conn.execute(
                    "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                    (fmt_amt(new_used, camp_dec), campaign_id),
                )

            if bound_row:
                conn.execute(
                    "UPDATE coupons SET status = 'USED', used_order_id = ?, used_recorded_at = ? WHERE coupon_id = ?",
                    (order_id, recorded_at, coupon_id),
                )

            conn.execute(
                """
                INSERT INTO campaign_usages (
                    order_id, campaign_id, coupon_id, discount_amount,
                    platform_subsidy, agent_subsidy, merchant_discount,
                    subsidy_consumed, status, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    order_id,
                    campaign_id,
                    coupon_id,
                    fmt_amt(disc_settled, camp_dec),
                    fmt_amt(p_sub, camp_dec),
                    fmt_amt(a_sub, camp_dec),
                    fmt_amt(m_disc, camp_dec),
                    fmt_amt(subsidy_consumed, camp_dec),
                    ordered_at,
                    recorded_at,
                ),
            )

            resolved_list.append({
                "coupon_id": coupon_id,
                "campaign_id": campaign_id,
                "discount_amount": fmt_amt(disc_dec, decimals),
                "platform_ratio": str(p_ratio),
                "agent_ratio": str(a_ratio),
                "merchant_ratio": str(m_ratio),
                "allowed_categories": allowed_cats,
            })

        return 200, "", resolved_list

    def _revert_order_coupons_on_nonfault_cancel(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        cancelled_at: str,
        recorded_at: str,
    ) -> None:
        usages = conn.execute(
            "SELECT usage_id, campaign_id, coupon_id, subsidy_consumed FROM campaign_usages "
            "WHERE order_id = ? AND status = 'ACTIVE' ORDER BY usage_id ASC",
            (order_id,),
        ).fetchall()

        for u in usages:
            camp_id = u["campaign_id"]
            cpn_id = u["coupon_id"]
            if camp_id:
                camp_row = conn.execute(
                    "SELECT currency, budget_used FROM campaigns WHERE campaign_id = ?",
                    (camp_id,),
                ).fetchone()
                if camp_row:
                    c_dec = self.org_service.get_currency_decimals(conn, camp_row["currency"])
                    zero = quantize_amt(Decimal("0"), c_dec)
                    cur_used = quantize_amt(to_dec(camp_row["budget_used"]) or zero, c_dec)
                    sub = quantize_amt(to_dec(u["subsidy_consumed"]) or zero, c_dec)
                    new_used = max(zero, quantize_amt(cur_used - sub, c_dec))
                    conn.execute(
                        "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                        (fmt_amt(new_used, c_dec), camp_id),
                    )
            if cpn_id:
                conn.execute(
                    "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL, used_recorded_at = NULL WHERE coupon_id = ?",
                    (cpn_id,),
                )
            conn.execute(
                """
                UPDATE campaign_usages SET
                    status = 'REVERTED',
                    reverted_at = ?,
                    reverted_recorded_at = ?
                WHERE usage_id = ?
                """,
                (cancelled_at, recorded_at, u["usage_id"]),
            )

    # -------------------- #07 创建订单 --------------------
    def create_order(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ok_valid, err_code = self._validate_create_payload(payload)
        if not ok_valid:
            return 400, {"ok": False, "error": err_code}

        event_id = str(payload.get("event_id") or "").strip()
        order_id = str(payload.get("order_id") or "").strip()
        channel = str(payload.get("channel") or "APP").strip()
        country = str(payload.get("country") or "").strip().upper()
        store_id = str(payload.get("store_id") or "").strip()
        rider_id = str(payload.get("rider_id") or "").strip() or None
        order_currency = str(payload.get("order_currency") or "").strip().upper()
        lines = payload.get("lines") or []
        tax_charged = payload.get("tax_charged")
        if tax_charged is not None:
            tax_charged = str(tax_charged).strip() or None
        raw_coupons = payload.get("coupons") or []
        delivery_pricing = payload.get("delivery_pricing") or {}
        customer_paid = str(payload.get("customer_paid")).strip()
        fx_rate = payload.get("fx_rate")
        if fx_rate is not None:
            fx_rate = str(fx_rate).strip() or None
        ordered_at = str(payload.get("ordered_at")).strip()
        recorded_at = str(payload.get("recorded_at") or ordered_at).strip()

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT order_id, status, settlement_currency, splits_json FROM orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if existing:
                resp: dict[str, Any] = {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": existing["status"],
                }
                if existing["status"] in ("COMPLETED", "CANCELLED") and existing["splits_json"]:
                    resp["settlement_currency"] = existing["settlement_currency"]
                    resp["splits"] = json.loads(existing["splits_json"])
                return 200, resp

            if event_id:
                seen = conn.execute(
                    "SELECT order_id FROM order_events_seen WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if seen:
                    return 200, {
                        "ok": True,
                        "order_id": seen["order_id"],
                        "duplicate": True,
                        "status": "CREATED",
                    }

            store_status = self.org_service.get_store_status_at(conn, store_id, ordered_at)
            if store_status != "ACTIVE":
                return 409, {
                    "ok": False,
                    "error": "STORE_NOT_ACTIVE",
                    "store_id": store_id,
                    "status": store_status,
                }

            # 跨境订单汇率锁定：当 order_currency != settlement_currency 且未显式传 fx_rate 时自动查询中间牌价
            active_rule = self.org_service.match_active_rule(conn, country, ordered_at)
            if active_rule and order_currency != active_rule["settlement_currency"] and not fx_rate:
                quote = self.org_service.lookup_fx_quote_in_db(
                    conn, order_currency, active_rule["settlement_currency"], ordered_at[:10]
                )
                if not quote:
                    return 409, {
                        "ok": False,
                        "error": "FX_RATE_NOT_AVAILABLE",
                        "base_currency": order_currency,
                        "quote_currency": active_rule["settlement_currency"],
                    }
                fx_rate = quote["rate"]

            cpn_st, cpn_err, resolved_coupons = self._resolve_and_reserve_coupons(
                conn=conn,
                order_id=order_id,
                order_currency=order_currency,
                fx_rate=fx_rate,
                lines=lines,
                raw_coupons=raw_coupons,
                ordered_at=ordered_at,
                recorded_at=recorded_at,
            )
            if cpn_st != 200:
                return cpn_st, {"ok": False, "error": cpn_err}

            merchant_id, agent_id, _ = self.org_service.get_store_attribution(conn, store_id, at_time=ordered_at)

            conn.execute(
                """
                INSERT INTO orders (
                    order_id, create_event_id, channel, country, store_id, rider_id,
                    order_currency, fx_rate, status, funds_stage,
                    lines_json, tax_charged, coupons_json, resolved_coupons_json,
                    delivery_pricing_json, customer_paid, ordered_at, created_recorded_at,
                    merchant_id_at_occurrence, agent_id_at_occurrence
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', 'UNSETTLED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    event_id or f"CREATE_{order_id}",
                    channel,
                    country,
                    store_id,
                    rider_id,
                    order_currency,
                    fx_rate,
                    json.dumps(lines, ensure_ascii=False),
                    tax_charged,
                    json.dumps(raw_coupons, ensure_ascii=False),
                    json.dumps(resolved_coupons, ensure_ascii=False),
                    json.dumps(delivery_pricing, ensure_ascii=False),
                    customer_paid,
                    ordered_at,
                    recorded_at,
                    merchant_id,
                    agent_id,
                ),
            )
            if event_id:
                conn.execute(
                    "INSERT OR IGNORE INTO order_events_seen (event_id, order_id, event_type, recorded_at) VALUES (?, ?, 'CREATE', ?)",
                    (event_id, order_id, recorded_at),
                )

            maybe_trigger_named_fault("ORDER_CREATE")

            pending_evt = conn.execute(
                "SELECT event_type, event_id, payload_json FROM pending_order_events WHERE order_id = ?",
                (order_id,),
            ).fetchone()
            if pending_evt:
                conn.execute("DELETE FROM pending_order_events WHERE order_id = ?", (order_id,))
                evt_type = pending_evt["event_type"]
                evt_payload = json.loads(pending_evt["payload_json"])
                st_code, settle_resp = self._settle_existing_order(conn, order_id, evt_type, evt_payload)
                if st_code != 200:
                    return st_code, settle_resp
                return 200, {
                    "ok": True,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": settle_resp["status"],
                    "settlement_currency": settle_resp.get("settlement_currency"),
                    "splits": settle_resp.get("splits"),
                }

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": "CREATED",
        }

    # -------------------- #08 订单完单履约结算 --------------------
    def complete_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        event_id = str(payload.get("event_id") or "").strip()
        completed_at = str(payload.get("completed_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or completed_at).strip()
        if not order_id or not completed_at:
            return 400, {"ok": False, "error": "INVALID_COMPLETE_PAYLOAD"}
        try:
            parse_iso_dt(completed_at)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row:
                buf = conn.execute(
                    "SELECT event_type, event_id FROM pending_order_events WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                if buf:
                    if buf["event_type"] == "COMPLETE":
                        return 200, {
                            "ok": True,
                            "order_id": order_id,
                            "duplicate": True,
                            "status": "PENDING_CREATE",
                        }
                    return 409, {"ok": False, "error": "ORDER_ALREADY_PENDING_CANCEL"}

                conn.execute(
                    """
                    INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at)
                    VALUES (?, 'COMPLETE', ?, ?, ?)
                    """,
                    (order_id, event_id or f"CMP_{order_id}", json.dumps(payload, ensure_ascii=False), recorded_at),
                )
                maybe_trigger_named_fault("ORDER_COMPLETE_BUFFER")
                return 200, {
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
                    "splits": json.loads(ord_row["splits_json"] or "{}"),
                }
            if ord_row["status"] == "CANCELLED":
                return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}

            return self._settle_existing_order(conn, order_id, "COMPLETE", payload)

    # -------------------- #09 订单取消与违约餐损结算 --------------------
    def cancel_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        event_id = str(payload.get("event_id") or "").strip()
        stage = str(payload.get("stage") or "").strip().upper()
        fault_party = str(payload.get("fault_party") or "").strip().upper()
        cancelled_at = str(payload.get("cancelled_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or cancelled_at).strip()

        if (
            not order_id
            or stage not in VALID_CANCEL_STAGES
            or fault_party not in VALID_FAULT_PARTIES
            or not cancelled_at
        ):
            return 400, {"ok": False, "error": "INVALID_CANCEL_PAYLOAD"}
        try:
            parse_iso_dt(cancelled_at)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row:
                buf = conn.execute(
                    "SELECT event_type, event_id FROM pending_order_events WHERE order_id = ?",
                    (order_id,),
                ).fetchone()
                if buf:
                    if buf["event_type"] == "CANCEL":
                        return 200, {
                            "ok": True,
                            "order_id": order_id,
                            "duplicate": True,
                            "status": "PENDING_CREATE",
                        }
                    return 409, {"ok": False, "error": "ORDER_ALREADY_PENDING_COMPLETE"}

                conn.execute(
                    """
                    INSERT INTO pending_order_events (order_id, event_type, event_id, payload_json, recorded_at)
                    VALUES (?, 'CANCEL', ?, ?, ?)
                    """,
                    (order_id, event_id or f"CAN_{order_id}", json.dumps(payload, ensure_ascii=False), recorded_at),
                )
                maybe_trigger_named_fault("ORDER_CANCEL_BUFFER")
                return 200, {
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
                    "settlement_currency": ord_row["settlement_currency"],
                    "splits": json.loads(ord_row["splits_json"] or "{}"),
                }

            return self._settle_existing_order(conn, order_id, "CANCEL", payload)

    def _get_merchant_month_valid_gmv(
        self,
        conn: sqlite3.Connection,
        merchant_id: str | None,
        period: str,
        exclude_order_id: str | None = None,
    ) -> Decimal:
        if not merchant_id:
            return Decimal("0")
        rows = conn.execute(
            """
            SELECT le.net_items_delta, le.order_id
            FROM ledger_entries le
            JOIN orders o ON o.order_id = le.order_id
            WHERE o.merchant_id_at_occurrence = ?
              AND substr(o.occurred_at, 1, 7) = ?
              AND o.status = 'COMPLETED'
              AND le.entry_type IN ('SETTLEMENT', 'REFUND')
            """,
            (merchant_id, period),
        ).fetchall()
        total = Decimal("0")
        for r in rows:
            if exclude_order_id and r["order_id"] == exclude_order_id:
                continue
            total += to_dec(r["net_items_delta"]) or Decimal("0")
        return max(Decimal("0"), total)

    def _settle_existing_order(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        mode: str,
        event_payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        assert ord_row is not None
        ord_dict = dict(ord_row)

        event_id = str(event_payload.get("event_id") or "").strip()
        if mode == "COMPLETE":
            occurred_at = str(event_payload.get("completed_at") or ord_dict["ordered_at"]).strip()
            cancel_stage = None
            fault_party = None
            final_status = "COMPLETED"
            explanation = "Order completion settlement"
        else:
            occurred_at = str(event_payload.get("cancelled_at") or ord_dict["ordered_at"]).strip()
            cancel_stage = str(event_payload.get("stage") or "BEFORE_ACCEPT").strip().upper()
            fault_party = str(event_payload.get("fault_party") or "PLATFORM").strip().upper()
            final_status = "CANCELLED"
            explanation = f"Order cancellation settlement ({cancel_stage}/{fault_party})"

        recorded_at = str(event_payload.get("recorded_at") or occurred_at).strip()
        rider_id = str(event_payload.get("rider_id") or ord_dict.get("rider_id") or "").strip() or None
        country = ord_dict["country"]
        store_id = ord_dict["store_id"]

        if mode == "CANCEL" and cancel_stage == "BEFORE_ACCEPT":
            self._revert_order_coupons_on_nonfault_cancel(conn, order_id, occurred_at, recorded_at)

        merchant_id, agent_id, _ = self.org_service.get_store_attribution(
            conn, store_id, at_time=occurred_at
        )
        if not merchant_id:
            merchant_id = ord_dict.get("merchant_id_at_occurrence")
            agent_id = ord_dict.get("agent_id_at_occurrence")

        rule = self.org_service.get_effective_rule_for_order(
            conn,
            country=country,
            store_id=store_id,
            merchant_id=merchant_id,
            at_time=occurred_at,
            fallback_at_time=ord_dict["ordered_at"],
        )
        if not rule:
            return 404, {"ok": False, "error": "ACTIVE_RULE_NOT_FOUND", "country": country}

        fx_rate = ord_dict["fx_rate"]
        if not fx_rate and ord_dict["order_currency"] != rule["settlement_currency"]:
            quote = self.org_service.lookup_fx_quote_in_db(
                conn, ord_dict["order_currency"], rule["settlement_currency"], ord_dict["ordered_at"][:10]
            )
            if not quote:
                return 409, {"ok": False, "error": "FX_RATE_NOT_AVAILABLE"}
            fx_rate = quote["rate"]

        rider_info = self.org_service.get_rider_at(conn, rider_id or "", at_time=occurred_at)
        rider_tier = rider_info.get("tier") or "STANDARD"
        if not agent_id and rider_info.get("agent_id"):
            agent_id = rider_info.get("agent_id")

        natural_period = extract_period(occurred_at)
        posting_period = self.org_service.resolve_open_period(conn, country, natural_period, recorded_at)
        prior_gmv = self._get_merchant_month_valid_gmv(conn, merchant_id, natural_period, exclude_order_id=order_id)

        resolved_cpns_raw = ord_dict.get("resolved_coupons_json")
        if resolved_cpns_raw and resolved_cpns_raw != "[]":
            coupons_for_calc = json.loads(resolved_cpns_raw)
        else:
            coupons_for_calc = json.loads(ord_dict.get("coupons_json") or "[]")

        order_calc_input = {
            "order_id": order_id,
            "order_currency": ord_dict["order_currency"],
            "fx_rate": fx_rate,
            "lines": json.loads(ord_dict["lines_json"] or "[]"),
            "tax_charged": ord_dict["tax_charged"],
            "coupons": coupons_for_calc,
            "delivery_pricing": json.loads(ord_dict["delivery_pricing_json"] or "{}"),
            "customer_paid": ord_dict["customer_paid"],
        }
        calc_res = calculate_order_settlement(
            order=order_calc_input,
            rule=rule,
            rider_tier=rider_tier,
            prior_month_gmv=prior_gmv,
            mode=mode,
            cancel_stage=cancel_stage,
            fault_party=fault_party,
        )

        splits = calc_res["splits"]
        decimals = int(calc_res["currency_decimals"])
        ccy = calc_res["settlement_currency"]
        delay_days = int(rule.get("settlement_delay_days") or 0)
        zero = quantize_amt(Decimal("0"), decimals)

        m_delta = to_dec(splits["merchant_net"]) or zero
        p_delta = to_dec(splits["platform_net"]) or zero
        a_delta = to_dec(splits["agent_net"]) or zero
        r_delta = to_dec(splits["rider_net"]) or zero
        t_delta = to_dec(splits["tax_amount"]) or zero
        c_delta = to_dec(splits["customer_paid"]) or zero

        has_nonzero_funds = any(x != zero for x in (m_delta, p_delta, a_delta, r_delta, t_delta, c_delta))
        funds_stage = "PENDING" if (mode == "COMPLETE" or has_nonzero_funds) else "RELEASED"

        conn.execute(
            """
            UPDATE orders SET
                rider_id = ?,
                fx_rate = ?,
                settlement_currency = ?,
                currency_decimals = ?,
                fx_rate_used = ?,
                rule_id_used = ?,
                status = ?,
                funds_stage = ?,
                occurred_at = ?,
                settled_recorded_at = ?,
                merchant_id_at_occurrence = ?,
                agent_id_at_occurrence = ?,
                net_items_amount = ?,
                commission_base_amount = ?,
                gross_items_amount = ?,
                orig_platform_comm = ?,
                orig_agent_comm = ?,
                platform_subsidy = ?,
                agent_subsidy = ?,
                merchant_discount = ?,
                tax_breakdown_json = ?,
                splits_json = ?,
                settlement_delay_days = ?,
                cancel_stage = ?,
                fault_party = ?
            WHERE order_id = ?
            """,
            (
                rider_id,
                fx_rate,
                ccy,
                decimals,
                calc_res["fx_rate_used"],
                calc_res["rule_id_used"],
                final_status,
                funds_stage,
                occurred_at,
                recorded_at,
                merchant_id,
                agent_id,
                calc_res["net_items_amount"],
                calc_res["commission_base_amount"],
                calc_res["gross_items_amount"],
                calc_res["orig_platform_comm"],
                calc_res["orig_agent_comm"],
                calc_res["platform_subsidy"],
                calc_res["agent_subsidy"],
                calc_res["merchant_discount"],
                json.dumps(calc_res["tax_breakdown"], ensure_ascii=False),
                json.dumps(splits, ensure_ascii=False),
                delay_days,
                cancel_stage,
                fault_party,
                order_id,
            ),
        )

        seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
        next_seq = int(seq_row["next_seq"]) if seq_row else 1
        entry_id = f"LE_{next_seq:04d}"
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, order_id, entry_type, period, natural_period, country, currency,
                store_id, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta,
                tax_delta, customer_cash_delta, net_items_delta,
                platform_comm_delta, agent_comm_delta,
                tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
            ) VALUES (?, ?, 'SETTLEMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                order_id,
                posting_period,
                natural_period,
                country,
                ccy,
                store_id,
                merchant_id,
                agent_id,
                rider_id,
                splits["merchant_net"],
                splits["platform_net"],
                splits["agent_net"],
                splits["rider_net"],
                splits["tax_amount"],
                splits["customer_paid"],
                calc_res["commission_base_amount"],
                calc_res["orig_platform_comm"],
                calc_res["orig_agent_comm"],
                json.dumps(calc_res["tax_breakdown"], ensure_ascii=False),
                funds_stage,
                occurred_at,
                recorded_at,
                explanation,
            ),
        )

        if has_nonzero_funds:
            # 若该门店在 recorded_at 前已发生 ASSUME_LIABILITIES 过户，在途担保款由新商家承接
            lot_merchant_id, _ = self.org_service.resolve_liable_merchant_for_store_order(
                conn, store_id, merchant_id, agent_id, recorded_at
            )
            self.account_service.apply_order_settlement_to_accounts(
                conn=conn,
                order_id=order_id,
                currency=ccy,
                decimals=decimals,
                entity_deltas=[
                    (lot_merchant_id, m_delta),
                    (agent_id, a_delta),
                    (rider_id, r_delta),
                    ("HQ", p_delta),
                ],
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                direct_settled=False,
            )

        if event_id:
            conn.execute(
                "INSERT OR IGNORE INTO order_events_seen (event_id, order_id, event_type, recorded_at) VALUES (?, ?, ?, ?)",
                (event_id, order_id, mode, recorded_at),
            )

        if final_status == "COMPLETED":
            pending_refs = conn.execute(
                "SELECT seq_id, refund_id, payload_json FROM pending_refund_events WHERE order_id = ? ORDER BY seq_id ASC",
                (order_id,),
            ).fetchall()
            for pr in pending_refs:
                conn.execute("DELETE FROM pending_refund_events WHERE seq_id = ?", (pr["seq_id"],))
                ref_payload = json.loads(pr["payload_json"])
                self._apply_refund_in_tx(conn, order_id, ref_payload)

        maybe_trigger_named_fault(f"ORDER_{mode}")

        return 200, {
            "ok": True,
            "order_id": order_id,
            "duplicate": False,
            "status": final_status,
            "settlement_currency": ccy,
            "splits": splits,
        }

    # -------------------- #17 订单售后部分/全额退款 --------------------
    def create_refund(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        refund_id = str(payload.get("refund_id") or "").strip()
        event_id = str(payload.get("event_id") or refund_id).strip()
        reason = str(payload.get("reason") or "").strip().upper()
        refunded_at = str(payload.get("refunded_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or refunded_at).strip()

        if not order_id or not refund_id or reason not in VALID_REFUND_REASONS or not refunded_at:
            return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}
        try:
            parse_iso_dt(refunded_at)
            parse_iso_dt(recorded_at)
            tot_ref = to_dec(payload.get("total_refund_to_customer"))
            if tot_ref is None or tot_ref <= Decimal("0"):
                return 400, {"ok": False, "error": "INVALID_TOTAL_REFUND_AMOUNT"}
            deliv_ref = to_dec(payload.get("refund_delivery_amount", "0.00"))
            if deliv_ref is None or deliv_ref < Decimal("0") or deliv_ref > tot_ref:
                return 400, {"ok": False, "error": "INVALID_DELIVERY_REFUND_AMOUNT"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_REFUND_FIELDS"}

        with self.db.transaction(immediate=True) as conn:
            existing_ref = conn.execute(
                "SELECT refund_id, status FROM refunds WHERE refund_id = ?",
                (refund_id,),
            ).fetchone()
            if existing_ref:
                return 200, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": existing_ref["status"],
                }

            existing_pend = conn.execute(
                "SELECT refund_id FROM pending_refund_events WHERE refund_id = ?",
                (refund_id,),
            ).fetchone()
            if existing_pend:
                return 202, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": "PENDING_ORDER",
                }

            ord_row = conn.execute("SELECT status FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row or ord_row["status"] == "CREATED":
                conn.execute(
                    """
                    INSERT INTO pending_refund_events (refund_id, event_id, order_id, payload_json, recorded_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (refund_id, event_id, order_id, json.dumps(payload, ensure_ascii=False), recorded_at),
                )
                maybe_trigger_named_fault("REFUND_BUFFER")
                return 202, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "PENDING_ORDER",
                }

            if ord_row["status"] != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

            st_code, resp = self._apply_refund_in_tx(conn, order_id, payload)
            maybe_trigger_named_fault("ORDER_REFUND")
            return st_code, resp

    def _apply_refund_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        payload: dict[str, Any],
    ) -> tuple[int, dict[str, Any]]:
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        assert ord_row is not None
        ord_dict = dict(ord_row)

        refund_id = str(payload.get("refund_id") or "").strip()
        event_id = str(payload.get("event_id") or refund_id).strip()
        reason = str(payload.get("reason") or "FOOD_QUALITY").strip().upper()
        refunded_at = str(payload.get("refunded_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or refunded_at).strip()
        line_refunds = payload.get("line_refunds") or []

        ccy = ord_dict["settlement_currency"] or ord_dict["order_currency"]
        decimals = int(ord_dict["currency_decimals"] if ord_dict["currency_decimals"] is not None else 2)
        zero = quantize_amt(Decimal("0"), decimals)

        fx_in = payload.get("fx_rate")
        ord_fx = to_dec(ord_dict.get("fx_rate_used") or "1.0000") or Decimal("1")
        fx = (to_dec(fx_in) or ord_fx) if (fx_in is not None and str(fx_in).strip() != "") else ord_fx

        cur_total_ref = quantize_amt((to_dec(payload["total_refund_to_customer"]) or zero) * fx, decimals)
        cur_deliv_ref = quantize_amt((to_dec(payload.get("refund_delivery_amount") or "0") or zero) * fx, decimals)
        if payload.get("refund_items_amount") is not None and str(payload.get("refund_items_amount")).strip() != "":
            cur_items_ref = quantize_amt((to_dec(payload["refund_items_amount"]) or zero) * fx, decimals)
        else:
            cur_items_ref = quantize_amt(cur_total_ref - cur_deliv_ref, decimals)

        orig_splits = json.loads(ord_dict["splits_json"] or "{}")
        orig_cust_paid = quantize_amt(to_dec(orig_splits.get("customer_paid", ord_dict["customer_paid"])) or zero, decimals)
        dp = json.loads(ord_dict["delivery_pricing_json"] or "{}")
        orig_deliv_fee = quantize_amt((to_dec(dp.get("customer_delivery_fee", "0")) or zero) * ord_fx, decimals)
        orig_items_cust_paid = max(zero, quantize_amt(orig_cust_paid - orig_deliv_fee, decimals))

        prev_cust_ref = quantize_amt(to_dec(ord_dict.get("refunded_customer_total") or "0") or zero, decimals)
        prev_items_ref = quantize_amt(to_dec(ord_dict.get("refunded_items_total") or "0") or zero, decimals)
        prev_deliv_ref = quantize_amt(to_dec(ord_dict.get("refunded_delivery_total") or "0") or zero, decimals)

        new_cust_ref = quantize_amt(prev_cust_ref + cur_total_ref, decimals)
        new_items_ref = quantize_amt(prev_items_ref + cur_items_ref, decimals)
        new_deliv_ref = quantize_amt(prev_deliv_ref + cur_deliv_ref, decimals)

        if new_cust_ref > orig_cust_paid or new_deliv_ref > orig_deliv_fee:
            return 409, {"ok": False, "error": "REFUND_EXCEEDS_PAID_AMOUNT"}

        lines = json.loads(ord_dict["lines_json"] or "[]")
        line_map = {str(l.get("line_id")): l for l in lines}
        refunded_lines: dict[str, str] = json.loads(ord_dict.get("refunded_line_amounts_json") or "{}")

        for lr in line_refunds:
            lid = str(lr.get("line_id") or "")
            if lid not in line_map:
                return 400, {"ok": False, "error": "UNKNOWN_LINE_ID"}
            l_amt = quantize_amt((to_dec(lr.get("refund_amount")) or zero) * fx, decimals)
            if l_amt < zero:
                return 400, {"ok": False, "error": "NEGATIVE_LINE_REFUND"}
            orig_l_amt = quantize_amt(
                (to_dec(line_map[lid]["unit_price"]) or zero) * Decimal(int(line_map[lid]["qty"])) * ord_fx,
                decimals,
            )
            new_l_amt = quantize_amt((to_dec(refunded_lines.get(lid, "0")) or zero) + l_amt, decimals)
            if new_l_amt > orig_l_amt:
                return 409, {"ok": False, "error": "LINE_REFUND_EXCEEDS_LINE_TOTAL"}
            refunded_lines[lid] = fmt_amt(new_l_amt, decimals)

        le_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'REFUND') ORDER BY seq_id ASC",
            (order_id,),
        ).fetchall()

        init_m = quantize_amt(to_dec(orig_splits["merchant_net"]) or zero, decimals)
        init_p = quantize_amt(to_dec(orig_splits["platform_net"]) or zero, decimals)
        init_a = quantize_amt(to_dec(orig_splits["agent_net"]) or zero, decimals)
        init_r = quantize_amt(to_dec(orig_splits["rider_net"]) or zero, decimals)
        init_t = quantize_amt(to_dec(orig_splits["tax_amount"]) or zero, decimals)
        init_net_items = quantize_amt(
            to_dec(ord_dict.get("commission_base_amount") or ord_dict.get("net_items_amount") or "0") or zero,
            decimals,
        )
        if ord_dict.get("orig_platform_comm") is not None:
            init_p_comm = quantize_amt(to_dec(ord_dict["orig_platform_comm"]) or zero, decimals)
            init_a_comm = quantize_amt(to_dec(ord_dict["orig_agent_comm"]) or zero, decimals)
        else:
            init_a_comm = init_a
            init_p_comm = max(zero, quantize_amt(init_net_items - init_m - init_a, decimals))

        init_tax_bd_raw = json.loads(ord_dict.get("tax_breakdown_json") or "{}")
        init_tax_bd = {cat: quantize_amt(to_dec(v) or zero, decimals) for cat, v in init_tax_bd_raw.items()}

        cur_m_sum = cur_p_sum = cur_a_sum = cur_r_sum = cur_t_sum = cur_c_sum = zero
        cur_net_items_sum = cur_p_comm_sum = cur_a_comm_sum = zero
        cur_tax_bd: dict[str, Decimal] = {cat: zero for cat in init_tax_bd}

        for le in le_rows:
            cur_m_sum = quantize_amt(cur_m_sum + (to_dec(le["merchant_delta"]) or zero), decimals)
            cur_p_sum = quantize_amt(cur_p_sum + (to_dec(le["platform_delta"]) or zero), decimals)
            cur_a_sum = quantize_amt(cur_a_sum + (to_dec(le["agent_delta"]) or zero), decimals)
            cur_r_sum = quantize_amt(cur_r_sum + (to_dec(le["rider_delta"]) or zero), decimals)
            cur_t_sum = quantize_amt(cur_t_sum + (to_dec(le["tax_delta"]) or zero), decimals)
            cur_c_sum = quantize_amt(cur_c_sum + (to_dec(le["customer_cash_delta"]) or zero), decimals)
            cur_net_items_sum = quantize_amt(cur_net_items_sum + (to_dec(le["net_items_delta"]) or zero), decimals)

            if le["platform_comm_delta"] is not None:
                cur_p_comm_sum = quantize_amt(cur_p_comm_sum + (to_dec(le["platform_comm_delta"]) or zero), decimals)
                cur_a_comm_sum = quantize_amt(cur_a_comm_sum + (to_dec(le["agent_comm_delta"]) or zero), decimals)
            elif le["entry_type"] == "SETTLEMENT":
                cur_p_comm_sum = quantize_amt(cur_p_comm_sum + init_p_comm, decimals)
                cur_a_comm_sum = quantize_amt(cur_a_comm_sum + init_a_comm, decimals)

            ltb = json.loads(le["tax_breakdown_json"] or "{}")
            for cat, v in ltb.items():
                cur_tax_bd[cat] = quantize_amt(cur_tax_bd.get(cat, zero) + (to_dec(v) or zero), decimals)

        if reason == "GOODWILL":
            c_delta = quantize_amt(-cur_total_ref, decimals)
            p_delta = quantize_amt(-cur_total_ref, decimals)
            m_delta = a_delta = r_delta = t_delta = zero
            net_items_delta = p_comm_delta = a_comm_delta = zero
            ref_tax_bd: dict[str, str] = {}
        elif reason == "ORDER_ABORTED" and new_cust_ref == orig_cust_paid:
            c_delta = quantize_amt(-cur_c_sum, decimals)
            m_delta = quantize_amt(-cur_m_sum, decimals)
            p_delta = quantize_amt(-cur_p_sum, decimals)
            a_delta = quantize_amt(-cur_a_sum, decimals)
            r_delta = quantize_amt(-cur_r_sum, decimals)
            t_delta = quantize_amt(-cur_t_sum, decimals)
            net_items_delta = quantize_amt(-cur_net_items_sum, decimals)
            p_comm_delta = quantize_amt(-cur_p_comm_sum, decimals)
            a_comm_delta = quantize_amt(-cur_a_comm_sum, decimals)
            ref_tax_bd = {cat: fmt_amt(-val, decimals) for cat, val in cur_tax_bd.items()}
        else:
            r_items = (new_items_ref / orig_items_cust_paid) if orig_items_cust_paid > zero else Decimal("1")
            r_items = min(Decimal("1"), max(Decimal("0"), r_items))
            r_deliv = (new_deliv_ref / orig_deliv_fee) if orig_deliv_fee > zero else Decimal("0")
            r_deliv = min(Decimal("1"), max(Decimal("0"), r_deliv))

            cat_orig_totals: dict[str, Decimal] = {}
            cat_ref_totals: dict[str, Decimal] = {}
            for l in lines:
                lid = str(l.get("line_id"))
                cat = str(l.get("category") or "DEFAULT").strip()
                l_orig = quantize_amt((to_dec(l["unit_price"]) or zero) * Decimal(int(l["qty"])) * ord_fx, decimals)
                cat_orig_totals[cat] = quantize_amt(cat_orig_totals.get(cat, zero) + l_orig, decimals)
                l_ref = quantize_amt(to_dec(refunded_lines.get(lid, "0")) or zero, decimals)
                cat_ref_totals[cat] = quantize_amt(cat_ref_totals.get(cat, zero) + l_ref, decimals)

            use_cat_ratios = bool(line_refunds) and sum(cat_ref_totals.values(), zero) > zero

            delta_cat_tax: dict[str, Decimal] = {}
            for cat, init_ct in init_tax_bd.items():
                if use_cat_ratios and cat_orig_totals.get(cat, zero) > zero:
                    rc = min(Decimal("1"), cat_ref_totals.get(cat, zero) / cat_orig_totals[cat])
                else:
                    rc = r_items
                target_rem_ct = quantize_amt(init_ct - quantize_amt(init_ct * rc, decimals), decimals)
                delta_cat_tax[cat] = quantize_amt(target_rem_ct - cur_tax_bd.get(cat, zero), decimals)

            explicit_ref_tax = payload.get("refund_tax_amount")
            if explicit_ref_tax is not None and str(explicit_ref_tax).strip() != "":
                t_delta = quantize_amt(-(to_dec(explicit_ref_tax) or zero) * fx, decimals)
                if delta_cat_tax:
                    diff_t = quantize_amt(t_delta - sum(delta_cat_tax.values(), zero), decimals)
                    if diff_t != zero:
                        largest_c = max(init_tax_bd.keys(), key=lambda k: init_tax_bd[k])
                        delta_cat_tax[largest_c] = quantize_amt(delta_cat_tax[largest_c] + diff_t, decimals)
            else:
                t_delta = quantize_amt(sum(delta_cat_tax.values(), zero), decimals)

            ref_tax_bd = {cat: fmt_amt(val, decimals) for cat, val in delta_cat_tax.items()}

            if reason == "ORDER_ABORTED":
                target_rem_r = quantize_amt(init_r - quantize_amt(init_r * r_deliv, decimals), decimals)
                r_delta = quantize_amt(target_rem_r - cur_r_sum, decimals)
            else:
                r_delta = zero

            target_rem_a = quantize_amt(init_a - quantize_amt(init_a * r_items, decimals), decimals)
            a_delta = quantize_amt(target_rem_a - cur_a_sum, decimals)
            target_rem_a_comm = quantize_amt(init_a_comm - quantize_amt(init_a_comm * r_items, decimals), decimals)
            a_comm_delta = quantize_amt(target_rem_a_comm - cur_a_comm_sum, decimals)

            init_p_deliv = quantize_amt(orig_deliv_fee - init_r, decimals)
            init_p_items = quantize_amt(init_p - init_p_deliv, decimals)
            target_rem_p_items = quantize_amt(init_p_items - quantize_amt(init_p_items * r_items, decimals), decimals)
            if reason == "ORDER_ABORTED":
                target_rem_p_deliv = quantize_amt(init_p_deliv - quantize_amt(init_p_deliv * r_deliv, decimals), decimals)
            else:
                target_rem_p_deliv = init_p_deliv
            target_rem_p = quantize_amt(target_rem_p_items + target_rem_p_deliv, decimals)
            p_delta = quantize_amt(target_rem_p - cur_p_sum, decimals)

            target_rem_p_comm = quantize_amt(init_p_comm - quantize_amt(init_p_comm * r_items, decimals), decimals)
            p_comm_delta = quantize_amt(target_rem_p_comm - cur_p_comm_sum, decimals)

            target_rem_net_items = quantize_amt(init_net_items - quantize_amt(init_net_items * r_items, decimals), decimals)
            net_items_delta = quantize_amt(target_rem_net_items - cur_net_items_sum, decimals)

            c_delta = quantize_amt(-cur_total_ref, decimals)
            m_delta = quantize_amt(c_delta - t_delta - p_delta - a_delta - r_delta, decimals)

        conn.execute(
            """
            UPDATE orders SET
                refunded_customer_total = ?,
                refunded_items_total = ?,
                refunded_delivery_total = ?,
                refunded_line_amounts_json = ?
            WHERE order_id = ?
            """,
            (
                fmt_amt(new_cust_ref, decimals),
                fmt_amt(new_items_ref, decimals),
                fmt_amt(new_deliv_ref, decimals),
                json.dumps(refunded_lines, ensure_ascii=False),
                order_id,
            ),
        )

        conn.execute(
            """
            INSERT INTO refunds (
                refund_id, event_id, order_id, reason, line_refunds_json,
                refund_items_amount, refund_delivery_amount, refund_tax_amount,
                total_refund_to_customer, fx_rate, status, refunded_at, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?)
            """,
            (
                refund_id,
                event_id,
                order_id,
                reason,
                json.dumps(line_refunds, ensure_ascii=False),
                fmt_amt(cur_items_ref, decimals),
                fmt_amt(cur_deliv_ref, decimals),
                fmt_amt(-t_delta, decimals),
                fmt_amt(cur_total_ref, decimals),
                str(fx_in) if fx_in is not None else None,
                refunded_at,
                recorded_at,
            ),
        )

        # 结合门店并购过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）判定本次售后退款的责任商家与代理
        liable_merchant_id, liable_agent_id = self.org_service.resolve_liable_merchant_for_store_order(
            conn=conn,
            store_id=ord_dict["store_id"],
            orig_merchant_id=ord_dict["merchant_id_at_occurrence"],
            orig_agent_id=ord_dict["agent_id_at_occurrence"],
            event_time=refunded_at,
        )
        rider_id = ord_dict["rider_id"]

        natural_period = extract_period(ord_dict["occurred_at"] or refunded_at)
        ref_event_period = extract_period(refunded_at)
        posting_period = self.org_service.resolve_open_period(
            conn, ord_dict["country"], natural_period, recorded_at
        )
        # 若自然归属月已封账，确保不会落入已封账的月份
        if posting_period != natural_period:
            posting_period = self.org_service.resolve_open_period(
                conn, ord_dict["country"], max(natural_period, ref_event_period), recorded_at
            )

        seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
        next_seq = int(seq_row["next_seq"]) if seq_row else 1
        entry_id = f"LE_{next_seq:04d}"

        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, order_id, entry_type, period, natural_period, country, currency,
                store_id, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta,
                tax_delta, customer_cash_delta, net_items_delta,
                platform_comm_delta, agent_comm_delta, ref_id,
                tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
            ) VALUES (?, ?, 'REFUND', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                order_id,
                posting_period,
                natural_period,
                ord_dict["country"],
                ccy,
                ord_dict["store_id"],
                liable_merchant_id,
                liable_agent_id,
                rider_id,
                fmt_amt(m_delta, decimals),
                fmt_amt(p_delta, decimals),
                fmt_amt(a_delta, decimals),
                fmt_amt(r_delta, decimals),
                fmt_amt(t_delta, decimals),
                fmt_amt(c_delta, decimals),
                fmt_amt(net_items_delta, decimals),
                fmt_amt(p_comm_delta, decimals),
                fmt_amt(a_comm_delta, decimals),
                refund_id,
                json.dumps(ref_tax_bd, ensure_ascii=False),
                ord_dict["funds_stage"],
                refunded_at,
                recorded_at,
                f"Order refund ({reason}: {refund_id})",
            ),
        )

        self.account_service.apply_order_adjustment_to_accounts(
            conn=conn,
            order_id=order_id,
            funds_stage=ord_dict["funds_stage"],
            currency=ccy,
            decimals=decimals,
            entity_deltas=[
                (liable_merchant_id, m_delta),
                (liable_agent_id, a_delta),
                (rider_id, r_delta),
                ("HQ", p_delta),
            ],
            ref_id=refund_id,
            movement_type="ORDER_REFUND",
            occurred_at=refunded_at,
            recorded_at=recorded_at,
        )

        return 200, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "APPLIED",
        }

    # -------------------- #18 查询订单历史退款列表 --------------------
    def list_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

            store_id = ord_row["store_id"]
            merch_occ = ord_row["merchant_id_at_occurrence"]
            agent_occ = ord_row["agent_id_at_occurrence"]
            curr_merch, curr_agent, _ = self.org_service.get_store_attribution(conn, store_id, as_of=as_of)

            actor_id = (get_actor_id() or "HQ").strip() or "HQ"
            allowed_entities = {
                "HQ",
                store_id,
                merch_occ,
                agent_occ,
                curr_merch,
                curr_agent,
                ord_row["rider_id"],
            }
            if actor_id not in allowed_entities and not self.org_service.check_actor_can_access_org(
                conn, actor_id, store_id, as_of=as_of
            ):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = int(ord_row["currency_decimals"] if ord_row["currency_decimals"] is not None else 2)
            zero = quantize_amt(Decimal("0"), decimals)

            rows = conn.execute(
                "SELECT refund_id, reason, total_refund_to_customer, status, refunded_at, recorded_at "
                "FROM refunds WHERE order_id = ? ORDER BY seq_id ASC",
                (order_id,),
            ).fetchall()

            ref_list: list[dict[str, Any]] = []
            total_ref = zero
            for r in rows:
                if as_of and (not iso_le(r["recorded_at"], as_of) or not iso_le(r["refunded_at"], as_of)):
                    continue
                amt = quantize_amt(to_dec(r["total_refund_to_customer"]) or zero, decimals)
                total_ref = quantize_amt(total_ref + amt, decimals)
                ref_list.append({
                    "refund_id": r["refund_id"],
                    "reason": r["reason"],
                    "total_refund_to_customer": fmt_amt(amt, decimals),
                    "status": r["status"],
                    "refunded_at": r["refunded_at"],
                })

            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(ref_list),
                "refunded_total": fmt_amt(total_ref, decimals),
                "refunds": ref_list,
            }
        finally:
            conn.close()

    # -------------------- #19 已完单追加骑手补贴 --------------------
    def adjust_delivery(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        adjustment_id = str(payload.get("adjustment_id") or "").strip()
        reason = str(payload.get("reason") or "").strip()
        occurred_at = str(payload.get("occurred_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or occurred_at).strip()

        if not order_id or not adjustment_id or not occurred_at:
            return 400, {"ok": False, "error": "INVALID_DELIVERY_ADJUSTMENT_PAYLOAD"}
        try:
            parse_iso_dt(occurred_at)
            parse_iso_dt(recorded_at)
            extra = to_dec(payload.get("extra_rider_payout"))
            p_ratio = to_dec(payload.get("platform_share_ratio", "1.00"))
            a_ratio = to_dec(payload.get("agent_share_ratio", "0.00"))
            if (
                extra is None or extra <= Decimal("0")
                or p_ratio is None or p_ratio < Decimal("0")
                or a_ratio is None or a_ratio < Decimal("0")
            ):
                return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_AMOUNTS"}
            if quantize_amt(p_ratio + a_ratio, 6) != Decimal("1.000000"):
                return 400, {"ok": False, "error": "SHARE_RATIOS_MUST_SUM_TO_ONE"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_ADJUSTMENT_NUMBERS"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?",
                (adjustment_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "adjustment_id": adjustment_id,
                    "order_id": order_id,
                }

            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
            if ord_row["status"] != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

            ccy = ord_row["settlement_currency"] or ord_row["order_currency"]
            decimals = int(ord_row["currency_decimals"] if ord_row["currency_decimals"] is not None else 2)
            zero = quantize_amt(Decimal("0"), decimals)
            zero_str = fmt_amt(zero, decimals)

            r_delta = quantize_amt(extra, decimals)
            p_share = quantize_amt(r_delta * p_ratio, decimals)
            a_share = quantize_amt(r_delta - p_share, decimals)
            p_delta = quantize_amt(-p_share, decimals)
            a_delta = quantize_amt(-a_share, decimals)

            conn.execute(
                """
                INSERT INTO delivery_adjustments (
                    adjustment_id, order_id, extra_rider_payout,
                    platform_share_ratio, agent_share_ratio, reason, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    adjustment_id,
                    order_id,
                    fmt_amt(r_delta, decimals),
                    str(p_ratio),
                    str(a_ratio),
                    reason,
                    occurred_at,
                    recorded_at,
                ),
            )

            seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row else 1
            entry_id = f"LE_{next_seq:04d}"
            natural_period = extract_period(occurred_at)
            posting_period = self.org_service.resolve_open_period(conn, ord_row["country"], natural_period, recorded_at)

            conn.execute(
                """
                INSERT INTO ledger_entries (
                    entry_id, order_id, entry_type, period, natural_period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta,
                    tax_delta, customer_cash_delta, net_items_delta,
                    platform_comm_delta, agent_comm_delta, ref_id,
                    tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
                ) VALUES (?, ?, 'DELIVERY_ADJUSTMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?)
                """,
                (
                    entry_id,
                    order_id,
                    posting_period,
                    natural_period,
                    ord_row["country"],
                    ccy,
                    ord_row["store_id"],
                    ord_row["merchant_id_at_occurrence"],
                    ord_row["agent_id_at_occurrence"],
                    ord_row["rider_id"],
                    zero_str,
                    fmt_amt(p_delta, decimals),
                    fmt_amt(a_delta, decimals),
                    fmt_amt(r_delta, decimals),
                    zero_str,
                    zero_str,
                    zero_str,
                    zero_str,
                    zero_str,
                    adjustment_id,
                    ord_row["funds_stage"],
                    occurred_at,
                    recorded_at,
                    f"Delivery subsidy adjustment ({adjustment_id})",
                ),
            )

            self.account_service.apply_order_adjustment_to_accounts(
                conn=conn,
                order_id=order_id,
                funds_stage=ord_row["funds_stage"],
                currency=ccy,
                decimals=decimals,
                entity_deltas=[
                    (ord_row["rider_id"], r_delta),
                    (ord_row["agent_id_at_occurrence"], a_delta),
                    ("HQ", p_delta),
                ],
                ref_id=adjustment_id,
                movement_type="DELIVERY_ADJUSTMENT",
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
            maybe_trigger_named_fault("DELIVERY_ADJUSTMENT")

        return 200, {
            "ok": True,
            "adjustment_id": adjustment_id,
            "order_id": order_id,
        }

    # -------------------- #12 单笔订单拆解与账本解释 --------------------
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not ord_row:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND", "order_id": order_id}

            if as_of and not iso_le(ord_row["created_recorded_at"], as_of):
                return 404, {"ok": False, "error": "ORDER_NOT_RECORDED_AS_OF", "order_id": order_id}

            store_id = ord_row["store_id"]
            merch_occ = ord_row["merchant_id_at_occurrence"]
            agent_occ = ord_row["agent_id_at_occurrence"]
            curr_merch, curr_agent, _ = self.org_service.get_store_attribution(conn, store_id, as_of=as_of)
            if not curr_merch:
                curr_merch = merch_occ
            if not curr_agent:
                curr_agent = agent_occ

            actor_id = (get_actor_id() or "HQ").strip() or "HQ"
            allowed_entities = {
                "HQ",
                store_id,
                merch_occ,
                agent_occ,
                curr_merch,
                curr_agent,
                ord_row["rider_id"],
            }
            if actor_id not in allowed_entities and not self.org_service.check_actor_can_access_org(
                conn, actor_id, store_id, as_of=as_of
            ):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            ccy = ord_row["settlement_currency"] or ord_row["order_currency"]
            decimals = int(ord_row["currency_decimals"] if ord_row["currency_decimals"] is not None else 2)
            zero = quantize_amt(Decimal("0"), decimals)

            raw_entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq_id ASC",
                (order_id,),
            ).fetchall()

            visible_entries: list[dict[str, Any]] = []
            m_sum = p_sum = a_sum = r_sum = t_sum = c_sum = zero
            tax_bd_accum: dict[str, Decimal] = {}

            for le in raw_entries:
                if as_of and (not iso_le(le["recorded_at"], as_of) or not iso_le(le["occurred_at"], as_of)):
                    continue
                m_d = quantize_amt(to_dec(le["merchant_delta"]) or zero, decimals)
                p_d = quantize_amt(to_dec(le["platform_delta"]) or zero, decimals)
                a_d = quantize_amt(to_dec(le["agent_delta"]) or zero, decimals)
                r_d = quantize_amt(to_dec(le["rider_delta"]) or zero, decimals)
                t_d = quantize_amt(to_dec(le["tax_delta"]) or zero, decimals)
                c_d = quantize_amt(to_dec(le["customer_cash_delta"]) or zero, decimals)

                m_sum = quantize_amt(m_sum + m_d, decimals)
                p_sum = quantize_amt(p_sum + p_d, decimals)
                a_sum = quantize_amt(a_sum + a_d, decimals)
                r_sum = quantize_amt(r_sum + r_d, decimals)
                t_sum = quantize_amt(t_sum + t_d, decimals)
                c_sum = quantize_amt(c_sum + c_d, decimals)

                le_tb = json.loads(le["tax_breakdown_json"] or "{}")
                for cat, val in le_tb.items():
                    tax_bd_accum[cat] = quantize_amt(
                        tax_bd_accum.get(cat, zero) + (to_dec(val) or zero),
                        decimals,
                    )

                visible_entries.append({
                    "entry_id": le["entry_id"],
                    "order_id": le["order_id"],
                    "entry_type": le["entry_type"],
                    "period": le["period"],
                    "currency": le["currency"],
                    "merchant_id": le["merchant_id"],
                    "agent_id": le["agent_id"],
                    "rider_id": le["rider_id"],
                    "merchant_delta": fmt_amt(m_d, decimals),
                    "platform_delta": fmt_amt(p_d, decimals),
                    "agent_delta": fmt_amt(a_d, decimals),
                    "rider_delta": fmt_amt(r_d, decimals),
                    "tax_delta": fmt_amt(t_d, decimals),
                    "customer_cash_delta": fmt_amt(c_d, decimals),
                    "occurred_at": le["occurred_at"],
                    "recorded_at": le["recorded_at"],
                    "explanation": le["explanation"],
                })

            if not visible_entries:
                eff_status = "CREATED"
                eff_funds_stage = "UNSETTLED"
                tax_breakdown_out = {}
            else:
                eff_status = ord_row["status"]
                if ord_row["funds_stage"] == "RELEASED":
                    rel_rec = ord_row["release_recorded_at"]
                    rel_at = ord_row["released_at"]
                    if as_of and rel_rec and rel_at:
                        if iso_le(rel_rec, as_of) and iso_le(rel_at, as_of):
                            eff_funds_stage = "RELEASED"
                        else:
                            eff_funds_stage = "PENDING"
                    else:
                        eff_funds_stage = "RELEASED"
                else:
                    eff_funds_stage = ord_row["funds_stage"]
                tax_breakdown_out = {cat: fmt_amt(val, decimals) for cat, val in tax_bd_accum.items()}

            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": eff_status,
                "funds_stage": eff_funds_stage,
                "as_of": as_of,
                "settlement_currency": ccy,
                "fx_rate_used": ord_row["fx_rate_used"] or "1.0000",
                "rule_id_used": ord_row["rule_id_used"],
                "attribution": {
                    "store_id": store_id,
                    "merchant_id_at_occurrence": merch_occ,
                    "agent_id_at_occurrence": agent_occ,
                    "current_merchant_id": curr_merch,
                    "current_agent_id": curr_agent,
                },
                "tax_breakdown": tax_breakdown_out,
                "net_splits": {
                    "customer_paid": fmt_amt(c_sum, decimals),
                    "merchant_net": fmt_amt(m_sum, decimals),
                    "platform_net": fmt_amt(p_sum, decimals),
                    "agent_net": fmt_amt(a_sum, decimals),
                    "rider_net": fmt_amt(r_sum, decimals),
                    "tax_amount": fmt_amt(t_sum, decimals),
                },
                "ledger_entries": visible_entries,
            }
        finally:
            conn.close()
