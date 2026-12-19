# -*- coding: utf-8 -*-
"""第 2 轮扩展业务模块（#13–#28）：营销预算池、券、协议覆盖、售后退款、争议仲裁、增值扣费、追偿、阶梯清算与报表。"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault, get_actor_id
from domain import (
    allocate_proportional,
    format_tax_breakdown,
    get_active_rule,
    get_currency_decimals,
    get_merchant_debt_and_equity,
    get_org_snapshot,
    get_rider,
    get_rule_by_id,
    is_ancestor_or_self,
    progressive_fee_cumulative,
    resolve_contract_override,
    resolve_liability_owner,
    resolve_open_period,
    resolve_store_attribution,
)
from money import (
    ONE,
    ZERO,
    ValidationError,
    fmt,
    fmt_rate,
    norm_iso,
    now_iso,
    period_of,
    quantize,
    raw_iso,
    to_dec,
)

_VALID_REFUND_REASONS = {"ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL"}
_VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


class SettlementRound2Mixin:
    """混入 SettlementService，提供第 2 轮全部 16 个新增业务接口。"""

    # -------------------- #13 创建或更新联合营销活动池 --------------------
    def upsert_campaign(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            cid = str(payload.get("campaign_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            currency = str(payload.get("currency") or "").strip().upper()
            budget_cap = to_dec(payload.get("budget_cap"), "budget_cap")
            p_ratio = to_dec(payload.get("platform_ratio", "0"), allow_none=True)
            a_ratio = to_dec(payload.get("agent_ratio", "0"), allow_none=True)
            m_ratio = to_dec(payload.get("merchant_ratio", "0"), allow_none=True)
            min_order = to_dec(payload.get("min_order_amount", "0"), allow_none=True)
            allowed_cats = [str(c).upper() for c in (payload.get("allowed_categories") or [])]
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            eff_norm = norm_iso(eff_raw)
            eff_to_raw = raw_iso(payload.get("effective_to"), None)
            eff_to_norm = norm_iso(eff_to_raw) if eff_to_raw else None
            rec_raw = raw_iso(payload.get("recorded_at"), eff_raw)
            rec_norm = norm_iso(rec_raw)
            if not cid or not country or not currency or budget_cap < ZERO:
                return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}
            if p_ratio < ZERO or a_ratio < ZERO or m_ratio < ZERO or (p_ratio + a_ratio + m_ratio) != ONE:
                return 400, {"ok": False, "error": "INVALID_RATIO_SUM"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            dec = get_currency_decimals(conn, currency)
            conn.execute(
                """
                INSERT INTO campaigns(
                    campaign_id, country, currency, budget_cap,
                    platform_ratio, agent_ratio, merchant_ratio,
                    min_order_amount, allowed_categories_json,
                    effective_from, effective_from_raw, effective_to, effective_to_raw,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id) DO UPDATE SET
                    budget_cap = excluded.budget_cap,
                    platform_ratio = excluded.platform_ratio,
                    agent_ratio = excluded.agent_ratio,
                    merchant_ratio = excluded.merchant_ratio,
                    min_order_amount = excluded.min_order_amount,
                    allowed_categories_json = excluded.allowed_categories_json,
                    effective_from = excluded.effective_from,
                    effective_from_raw = excluded.effective_from_raw,
                    effective_to = excluded.effective_to,
                    effective_to_raw = excluded.effective_to_raw,
                    recorded_at = excluded.recorded_at,
                    recorded_at_raw = excluded.recorded_at_raw
                """,
                (
                    cid, country, currency, fmt(budget_cap, dec),
                    fmt_rate(p_ratio), fmt_rate(a_ratio), fmt_rate(m_ratio),
                    fmt(min_order, dec), json.dumps(allowed_cats, ensure_ascii=False),
                    eff_norm, eff_raw, eff_to_norm, eff_to_raw, rec_norm, rec_raw,
                ),
            )
            return 200, {"ok": True, "campaign_id": cid, "budget_cap": fmt(budget_cap, dec)}

    # -------------------- #14 查询营销活动预算状态 --------------------
    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            dec = get_currency_decimals(conn, row["currency"])
            clauses = ["campaign_id = ?"]
            params: list[Any] = [campaign_id]
            if as_of_norm is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_norm)
            by_order: dict[str, Decimal] = {}
            used = ZERO
            for ur in conn.execute(
                f"SELECT order_id, amount FROM campaign_usages WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall():
                amt = to_dec(ur["amount"])
                used += amt
                by_order[ur["order_id"]] = by_order.get(ur["order_id"], ZERO) + amt
            orders_count = sum(1 for v in by_order.values() if v > ZERO)
            cap = to_dec(row["budget_cap"])
            rem = max(ZERO, cap - used)
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": row["currency"],
                "budget_cap": fmt(cap, dec),
                "budget_used": fmt(used, dec),
                "budget_remaining": fmt(rem, dec),
                "orders_count": orders_count,
            }

    # -------------------- #15 发放绑定单次优惠券 --------------------
    def bind_coupon(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            coupon_id = str(payload.get("coupon_id") or "").strip()
            campaign_id = str(payload.get("campaign_id") or "").strip()
            discount = to_dec(payload.get("discount_amount"), "discount_amount")
            user_id = str(payload.get("user_id") or "").strip() or None
            exp_raw = raw_iso(payload.get("expires_at"), None)
            exp_norm = norm_iso(exp_raw) if exp_raw else None
            rec_raw = raw_iso(payload.get("recorded_at"), now_iso())
            rec_norm = norm_iso(rec_raw)
            if not coupon_id or not campaign_id or discount <= ZERO:
                return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            camp = conn.execute("SELECT currency FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if camp is None:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            existing = conn.execute("SELECT campaign_id, status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "coupon_id": coupon_id,
                    "campaign_id": existing["campaign_id"],
                    "status": existing["status"],
                    "duplicate": True,
                }
            dec = get_currency_decimals(conn, camp["currency"])
            conn.execute(
                """
                INSERT INTO coupons(
                    coupon_id, campaign_id, discount_amount, user_id,
                    expires_at, expires_at_raw, status, used_order_id,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, 'ISSUED', NULL, ?, ?)
                """,
                (coupon_id, campaign_id, fmt(discount, dec), user_id, exp_norm, exp_raw, rec_norm, rec_raw),
            )
            return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}

    # -------------------- #16 商家/门店专属协议覆盖 --------------------
    def override_contract(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            contract_id = str(payload.get("contract_id") or "").strip()
            target_id = str(payload.get("target_id") or "").strip()
            target_type = str(payload.get("target_type") or "MERCHANT").strip().upper()
            tiers = payload.get("commission_tiers") or []
            delay_raw = payload.get("settlement_delay_days")
            delay_days = int(delay_raw) if delay_raw is not None else None
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            eff_norm = norm_iso(eff_raw)
            eff_to_raw = raw_iso(payload.get("effective_to"), None)
            eff_to_norm = norm_iso(eff_to_raw) if eff_to_raw else None
            rec_raw = raw_iso(payload.get("recorded_at"), eff_raw)
            rec_norm = norm_iso(rec_raw)
            if not contract_id or not target_id or target_type not in ("MERCHANT", "STORE"):
                return 400, {"ok": False, "error": "INVALID_CONTRACT_PAYLOAD"}
        except (ValidationError, ValueError, TypeError) as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO contract_overrides(
                    contract_id, target_id, target_type, commission_tiers_json, settlement_delay_days,
                    effective_from, effective_from_raw, effective_to, effective_to_raw,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(contract_id) DO UPDATE SET
                    commission_tiers_json = excluded.commission_tiers_json,
                    settlement_delay_days = excluded.settlement_delay_days,
                    effective_from = excluded.effective_from,
                    effective_from_raw = excluded.effective_from_raw,
                    effective_to = excluded.effective_to,
                    effective_to_raw = excluded.effective_to_raw,
                    recorded_at = excluded.recorded_at,
                    recorded_at_raw = excluded.recorded_at_raw
                """,
                (
                    contract_id, target_id, target_type,
                    json.dumps(tiers, ensure_ascii=False), delay_days,
                    eff_norm, eff_raw, eff_to_norm, eff_to_raw, rec_norm, rec_raw,
                ),
            )
            return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}

    # -------------------- #17 订单售后部分/全额退款 --------------------
    def refund_order(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            refund_id = str(payload.get("refund_id") or "").strip()
            event_id = str(payload.get("event_id") or f"EVT_REF_{refund_id}").strip()
            reason = str(payload.get("reason") or "").strip().upper()
            total_ref = to_dec(payload.get("total_refund_to_customer"), "total_refund_to_customer")
            ref_raw = raw_iso(payload.get("refunded_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), ref_raw)
            ref_norm = norm_iso(ref_raw)
            rec_norm = norm_iso(rec_raw)
            if not refund_id or reason not in _VALID_REFUND_REASONS or total_ref <= ZERO:
                return 400, {"ok": False, "error": "INVALID_REFUND_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            # 幂等检查
            prev_r = conn.execute("SELECT status, total_refund_to_customer FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
            if prev_r is not None:
                return 200, {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": True,
                    "status": prev_r["status"],
                }
            prev_ev = self._get_processed_event(conn, event_id)
            if prev_ev is not None and prev_ev.get("status") != "PENDING_ORDER":
                return 200, {**prev_ev, "duplicate": True}

            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row is None or order_row["status"] == "CREATED":
                if prev_ev is not None:
                    return 202, {**prev_ev, "duplicate": True}
                conn.execute(
                    """
                    INSERT OR IGNORE INTO staged_events(event_id, order_id, event_type, payload_json, occurred_at, recorded_at, processed)
                    VALUES (?, ?, 'REFUND', ?, ?, ?, 0)
                    """,
                    (event_id, order_id, json.dumps(payload, ensure_ascii=False), ref_norm, rec_norm),
                )
                staged_resp = {
                    "ok": True,
                    "refund_id": refund_id,
                    "order_id": order_id,
                    "duplicate": False,
                    "status": "PENDING_ORDER",
                }
                self._save_processed_event(conn, event_id, "REFUND", order_id, rec_norm, staged_resp)
                return 202, staged_resp

            return self._apply_refund_in_tx(conn, order_id, payload, is_drain=False)

    def _apply_refund_in_tx(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        payload: dict[str, Any],
        *,
        is_drain: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if order_row["status"] == "CANCELLED":
            return 409, {"ok": False, "error": "ORDER_ALREADY_CANCELLED"}
        if order_row["status"] != "COMPLETED":
            return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

        refund_id = str(payload.get("refund_id") or "").strip()
        event_id = str(payload.get("event_id") or f"EVT_REF_{refund_id}").strip()
        reason = str(payload.get("reason") or "").strip().upper()
        decimals = int(order_row["currency_decimals"])
        total_ref_in = to_dec(payload.get("total_refund_to_customer"), "total_refund_to_customer")
        fx_override = to_dec(payload.get("fx_rate"), "fx_rate") if payload.get("fx_rate") is not None else None
        order_fx = to_dec(order_row["fx_rate_used"], allow_none=True, default=ONE)
        if order_row["order_currency"] != order_row["settlement_currency"]:
            eff_ref_fx = fx_override if fx_override is not None else order_fx
            total_ref = quantize(total_ref_in * eff_ref_fx, decimals)
            total_ref_order_ccy = quantize(total_ref_in * order_fx, decimals)
        else:
            total_ref = quantize(total_ref_in, decimals)
            total_ref_order_ccy = total_ref

        ref_raw = raw_iso(payload.get("refunded_at"), now_iso())
        rec_raw = raw_iso(payload.get("recorded_at"), ref_raw)
        ref_norm = norm_iso(ref_raw)
        rec_norm = norm_iso(rec_raw)

        existing = conn.execute("SELECT status FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
        if existing is not None:
            return 200, {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": True, "status": existing["status"]}

        orig_cust_paid = to_dec(order_row["customer_paid_settled"])
        already_refunded = to_dec(order_row["refunded_total"])
        if already_refunded + total_ref_order_ccy > orig_cust_paid + (Decimal("1").scaleb(-decimals) if fx_override else ZERO):
            # 允许微小汇率点差；同币种严禁超退
            if not (fx_override is not None and order_row["order_currency"] != order_row["settlement_currency"]):
                return 409, {"ok": False, "error": "REFUND_EXCEEDS_ORDER_TOTAL"}

        # 聚合本单已有账本基数（排除交付补贴追加与月度调差）
        le_rows = conn.execute(
            """
            SELECT entry_type, merchant_delta, platform_delta, agent_delta, rider_delta,
                   tax_delta, customer_cash_delta, commission_base_delta, platform_comm_delta, agent_comm_delta
            FROM ledger_entries WHERE order_id = ?
            """,
            (order_id,),
        ).fetchall()
        sum_m = sum((to_dec(r["merchant_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
        sum_p = sum((to_dec(r["platform_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
        sum_a = sum((to_dec(r["agent_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
        sum_r = sum((to_dec(r["rider_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
        sum_t = sum((to_dec(r["tax_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
        sum_c = sum((to_dec(r["customer_cash_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)

        ref_deliv = quantize(to_dec(payload.get("refund_delivery_amount", "0"), allow_none=True), decimals)
        line_refunds_in = payload.get("line_refunds") or []
        refund_items_amt_in = (
            to_dec(payload.get("refund_items_amount"), "refund_items_amount")
            if payload.get("refund_items_amount") is not None
            else None
        )
        explicit_tax = (
            quantize(to_dec(payload.get("refund_tax_amount"), "refund_tax_amount"), decimals)
            if payload.get("refund_tax_amount") is not None
            else None
        )

        orig_dp = json.loads(order_row["delivery_pricing_json"] or "{}")
        orig_cust_deliv = quantize(to_dec(orig_dp.get("customer_delivery_fee", "0"), allow_none=True), decimals)
        orig_rider_net = to_dec(order_row["rider_net"])
        orig_goods_net = to_dec(order_row["goods_net"])
        orig_goods_gross = to_dec(order_row["goods_gross"])
        orig_tax = to_dec(order_row["tax_amount"])
        orig_comm_base = to_dec(order_row["commission_base_net"]) or orig_goods_net
        orig_p_comm = to_dec(order_row["platform_commission_raw"])
        orig_a_comm = to_dec(order_row["agent_commission_raw"])
        orig_cpn_p = to_dec(order_row["coupon_platform_share"])
        orig_cpn_a = to_dec(order_row["coupon_agent_share"])
        tax_mode = order_row["tax_mode"] or "INCLUSIVE"

        # 退单前已累计退还的各项
        prev_ref_rows = conn.execute(
            "SELECT * FROM refunds WHERE order_id = ? AND status = 'APPLIED'", (order_id,)
        ).fetchall()
        already_items_gross = to_dec(order_row["refunded_items_gross"])
        already_items_net = to_dec(order_row["refunded_items_net"])
        already_deliv = to_dec(order_row["refunded_delivery"])
        already_tax = to_dec(order_row["refunded_tax"])
        already_p_comm_rev = sum((-to_dec(r["platform_comm_delta"]) for r in le_rows if r["entry_type"] == "REFUND"), ZERO)
        already_a_comm_rev = sum((-to_dec(r["agent_comm_delta"]) for r in le_rows if r["entry_type"] == "REFUND"), ZERO)
        already_rider_rev = sum((-to_dec(r["rider_delta"]) for r in le_rows if r["entry_type"] == "REFUND"), ZERO)
        already_cpn_p_rev = ZERO
        already_cpn_a_rev = ZERO
        for pr in prev_ref_rows:
            sp = json.loads(pr["splits_json"] or "{}")
            already_cpn_p_rev += to_dec(sp.get("coupon_platform_rev", "0"), allow_none=True)
            already_cpn_a_rev += to_dec(sp.get("coupon_agent_rev", "0"), allow_none=True)

        # 读取订单行（兼容 R1 升级老单）
        ol_rows = conn.execute(
            "SELECT * FROM order_lines WHERE order_id = ? ORDER BY id ASC", (order_id,)
        ).fetchall()
        lines_by_id = {r["line_id"]: r for r in ol_rows}

        is_full_abort_close = (
            reason == "ORDER_ABORTED"
            and already_refunded + total_ref_order_ccy >= orig_cust_paid
            and fx_override is None
        )

        ref_items_gross = ZERO
        ref_items_net = ZERO
        ref_tax = ZERO
        tax_breakdown: dict[str, Decimal] = {}
        line_updates: list[tuple[str, Decimal, Decimal, Decimal]] = []

        if reason == "GOODWILL":
            merchant_delta = ZERO
            agent_delta = ZERO
            rider_delta = ZERO
            tax_delta = ZERO
            platform_delta = -total_ref
            customer_cash_delta = -total_ref
            comm_base_delta = ZERO
            p_comm_delta = ZERO
            a_comm_delta = ZERO
            cpn_p_rev = ZERO
            cpn_a_rev = ZERO
        else:
            # 计算商品行退款拆分
            if line_refunds_in:
                for lr in line_refunds_in:
                    lid = str(lr.get("line_id") or "")
                    amt = quantize(to_dec(lr.get("refund_amount"), "line_refunds.refund_amount"), decimals)
                    if amt <= ZERO:
                        continue
                    ln = lines_by_id.get(lid)
                    if ln is None:
                        continue
                    eff_g = to_dec(ln["effective_gross"] if ln["effective_gross"] is not None else ln["line_gross"])
                    eff_n = to_dec(ln["effective_net"] if ln["effective_net"] is not None else ln["line_net"])
                    eff_t = to_dec(ln["effective_tax"] if ln["effective_tax"] is not None else ln["line_tax"])
                    prev_g = to_dec(ln["refunded_gross"])
                    prev_n = to_dec(ln["refunded_net"])
                    prev_t = to_dec(ln["refunded_tax"])
                    rem_g = max(ZERO, eff_g - prev_g)
                    amt = min(amt, rem_g) if rem_g > ZERO else amt
                    rate = to_dec(ln["tax_rate"])
                    if prev_g + amt >= eff_g:
                        l_net = max(ZERO, eff_n - prev_n)
                        l_tax = max(ZERO, eff_t - prev_t)
                    elif tax_mode == "INCLUSIVE":
                        l_net = quantize(amt / (ONE + rate), decimals)
                        l_tax = amt - l_net
                    else:
                        l_net = quantize(amt / (ONE + rate), decimals)
                        l_tax = amt - l_net
                    ref_items_gross += amt
                    ref_items_net += l_net
                    ref_tax += l_tax
                    tax_breakdown[ln["category"]] = tax_breakdown.get(ln["category"], ZERO) + l_tax
                    line_updates.append((lid, prev_g + amt, prev_n + l_net, prev_t + l_tax))
            else:
                target_items_g = (
                    quantize(refund_items_amt_in, decimals)
                    if refund_items_amt_in is not None
                    else max(ZERO, total_ref - ref_deliv)
                )
                rem_list = []
                for ln in ol_rows:
                    eff_g = to_dec(ln["effective_gross"] if ln["effective_gross"] is not None else ln["line_gross"])
                    prev_g = to_dec(ln["refunded_gross"])
                    rem_list.append(max(ZERO, eff_g - prev_g))
                allocs = allocate_proportional(target_items_g, rem_list, decimals) if ol_rows else []
                for ln, amt in zip(ol_rows, allocs):
                    if amt <= ZERO:
                        continue
                    eff_g = to_dec(ln["effective_gross"] if ln["effective_gross"] is not None else ln["line_gross"])
                    eff_n = to_dec(ln["effective_net"] if ln["effective_net"] is not None else ln["line_net"])
                    eff_t = to_dec(ln["effective_tax"] if ln["effective_tax"] is not None else ln["line_tax"])
                    prev_g = to_dec(ln["refunded_gross"])
                    prev_n = to_dec(ln["refunded_net"])
                    prev_t = to_dec(ln["refunded_tax"])
                    rate = to_dec(ln["tax_rate"])
                    if prev_g + amt >= eff_g:
                        l_net = max(ZERO, eff_n - prev_n)
                        l_tax = max(ZERO, eff_t - prev_t)
                    else:
                        l_net = quantize(amt / (ONE + rate), decimals)
                        l_tax = amt - l_net
                    ref_items_gross += amt
                    ref_items_net += l_net
                    ref_tax += l_tax
                    tax_breakdown[ln["category"]] = tax_breakdown.get(ln["category"], ZERO) + l_tax
                    line_updates.append((ln["line_id"], prev_g + amt, prev_n + l_net, prev_t + l_tax))

            if explicit_tax is not None:
                diff_t = explicit_tax - ref_tax
                ref_tax = explicit_tax
                if tax_mode == "INCLUSIVE":
                    ref_items_net = max(ZERO, ref_items_gross - ref_tax)
                if diff_t != ZERO and tax_breakdown:
                    top_cat = max(tax_breakdown.keys(), key=lambda c: abs(tax_breakdown[c]))
                    tax_breakdown[top_cat] = tax_breakdown[top_cat] + diff_t

            # 若有外部退汇汇率差，折算记账金额仍严格守恒 customer_cash_delta = -total_ref
            if is_full_abort_close:
                # 100% 履约中止退单：直接以现有账本余额取反，五方严格归零！
                merchant_delta = -sum_m
                platform_delta = -sum_p
                agent_delta = -sum_a
                rider_delta = -sum_r
                tax_delta = -sum_t
                customer_cash_delta = -sum_c
                p_comm_delta = -sum((to_dec(r["platform_comm_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
                a_comm_delta = -sum((to_dec(r["agent_comm_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
                comm_base_delta = -sum((to_dec(r["commission_base_delta"]) for r in le_rows if r["entry_type"] in ("SETTLEMENT", "REFUND")), ZERO)
                cpn_p_rev = orig_cpn_p - already_cpn_p_rev
                cpn_a_rev = orig_cpn_a - already_cpn_a_rev
                # 修正 ref_tax 与 tax_breakdown 总和一致
                tax_diff = (-tax_delta) - ref_tax
                if tax_diff != ZERO and tax_breakdown:
                    top_cat = max(tax_breakdown.keys(), key=lambda c: abs(tax_breakdown[c]))
                    tax_breakdown[top_cat] += tax_diff
                ref_tax = -tax_delta
            else:
                new_items_net = already_items_net + ref_items_net
                new_items_gross = already_items_gross + ref_items_gross
                if orig_goods_gross > ZERO:
                    cum_ratio = min(ONE, new_items_gross / orig_goods_gross)
                elif orig_goods_net > ZERO:
                    cum_ratio = min(ONE, new_items_net / orig_goods_net)
                else:
                    cum_ratio = ZERO

                p_comm_rev = quantize(orig_p_comm * cum_ratio, decimals) - already_p_comm_rev
                a_comm_rev = quantize(orig_a_comm * cum_ratio, decimals) - already_a_comm_rev
                p_comm_delta = -p_comm_rev
                a_comm_delta = -a_comm_rev
                comm_base_delta = -min(ref_items_net, max(ZERO, orig_comm_base - already_items_net))

                cpn_p_rev = quantize(orig_cpn_p * cum_ratio, decimals) - already_cpn_p_rev
                cpn_a_rev = quantize(orig_cpn_a * cum_ratio, decimals) - already_cpn_a_rev

                if reason == "ORDER_ABORTED" and ref_deliv > ZERO and orig_cust_deliv > ZERO:
                    cum_deliv_ratio = min(ONE, (already_deliv + ref_deliv) / orig_cust_deliv)
                    rider_rev = quantize(orig_rider_net * cum_deliv_ratio, decimals) - already_rider_rev
                    deliv_sub_rev = rider_rev - ref_deliv
                    rider_delta = -rider_rev
                else:
                    # FOOD_QUALITY / MISSING_ITEM / MERCHANT_DELAY: 骑手收入绝不扣回！
                    rider_delta = ZERO
                    deliv_sub_rev = ZERO

                tax_delta = -ref_tax
                platform_delta = p_comm_delta + deliv_sub_rev + cpn_p_rev
                agent_delta = a_comm_delta + cpn_a_rev
                customer_cash_delta = -total_ref
                # 五方严格守恒：尾差与未追回运费窟窿全部由商家承担
                merchant_delta = customer_cash_delta - platform_delta - agent_delta - rider_delta - tax_delta

        # 决定资金池归属：订单仍待结算则直冲 PENDING，已释放则直冲 SETTLED（负值自动转 debt_balance）
        funds_pool = "PENDING" if order_row["funds_stage"] == "PENDING" else "SETTLED"
        natural_period = period_of(ref_norm)
        period = resolve_open_period(conn, order_row["country"], natural_period, rec_norm)
        liab_merchant_id, liab_agent_id = resolve_liability_owner(conn, order_row, ref_norm)
        entry_id = self._next_entry_id(conn)

        for lid, ng, nn, nt in line_updates:
            conn.execute(
                "UPDATE order_lines SET refunded_gross = ?, refunded_net = ?, refunded_tax = ? WHERE order_id = ? AND line_id = ?",
                (fmt(ng, decimals), fmt(nn, decimals), fmt(nt, decimals), order_id, lid),
            )

        conn.execute(
            """
            UPDATE orders SET
                refunded_total = ?,
                refunded_items_gross = ?,
                refunded_items_net = ?,
                refunded_delivery = ?,
                refunded_tax = ?
            WHERE order_id = ?
            """,
            (
                fmt(already_refunded + total_ref_order_ccy, decimals),
                fmt(already_items_gross + ref_items_gross, decimals),
                fmt(already_items_net + ref_items_net, decimals),
                fmt(already_deliv + ref_deliv, decimals),
                fmt(already_tax + ref_tax, decimals),
                order_id,
            ),
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        splits_meta = {
            "customer_cash_delta": fmt(customer_cash_delta, decimals),
            "merchant_delta": fmt(merchant_delta, decimals),
            "platform_delta": fmt(platform_delta, decimals),
            "agent_delta": fmt(agent_delta, decimals),
            "rider_delta": fmt(rider_delta, decimals),
            "tax_delta": fmt(tax_delta, decimals),
            "coupon_platform_rev": fmt(cpn_p_rev, decimals),
            "coupon_agent_rev": fmt(cpn_a_rev, decimals),
        }

        conn.execute(
            """
            INSERT INTO refunds(
                refund_id, event_id, order_id, reason,
                items_gross, items_net, delivery_amount, tax_amount,
                tax_breakdown_json, total_refund_to_customer, status,
                refunded_at, refunded_at_raw, recorded_at, recorded_at_raw, splits_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?)
            """,
            (
                refund_id, event_id, order_id, reason,
                fmt(ref_items_gross, decimals), fmt(ref_items_net, decimals),
                fmt(ref_deliv, decimals), fmt(ref_tax, decimals),
                json.dumps(format_tax_breakdown(tax_breakdown, decimals), ensure_ascii=False),
                fmt(total_ref, decimals),
                ref_norm, ref_raw, rec_norm, rec_raw,
                json.dumps(splits_meta, ensure_ascii=False),
            ),
        )

        # 若为已释放订单，记录 released_at = rec_norm 以便 as_of 查询准确识别
        conn.execute(
            """
            INSERT INTO ledger_entries(
                entry_id, order_id, entry_type, period, country, currency,
                store_id, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                explanation, released_at, ref_id,
                commission_base_delta, platform_comm_delta, agent_comm_delta, meta_json
            ) VALUES (?, ?, 'REFUND', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id, order_id, period, order_row["country"], order_row["settlement_currency"],
                order_row["store_id"], liab_merchant_id,
                liab_agent_id, order_row["rider_id"],
                fmt(merchant_delta, decimals), fmt(platform_delta, decimals),
                fmt(agent_delta, decimals), fmt(rider_delta, decimals),
                fmt(tax_delta, decimals), fmt(customer_cash_delta, decimals),
                funds_pool, ref_norm, ref_raw, rec_norm, rec_raw,
                f"Order refund ({reason})",
                rec_norm if funds_pool == "SETTLED" else None,
                refund_id,
                fmt(comm_base_delta, decimals), fmt(p_comm_delta, decimals), fmt(a_comm_delta, decimals),
                json.dumps({"refund_id": refund_id, "reason": reason}, ensure_ascii=False),
            ),
        )

        resp = {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "APPLIED",
        }
        if is_drain:
            conn.execute(
                "UPDATE processed_events SET result_json = ? WHERE event_id = ?",
                (json.dumps(resp, ensure_ascii=False), event_id),
            )
        else:
            self._save_processed_event(conn, event_id, "REFUND", order_id, rec_norm, resp)
        return 200, resp

    # -------------------- #18 查询订单历史退款列表 --------------------
    def list_order_refunds(self, order_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row is None:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            cur_m, cur_a = resolve_store_attribution(conn, order_row["store_id"], at=as_of_norm, as_of=as_of_norm)
            allowed = (
                actor_id == "HQ"
                or actor_id == order_row["rider_id"]
                or is_ancestor_or_self(nodes, actor_id, order_row["store_id"])
                or is_ancestor_or_self(nodes, actor_id, order_row["merchant_id_at_occurrence"])
                or is_ancestor_or_self(nodes, actor_id, order_row["agent_id_at_occurrence"])
                or is_ancestor_or_self(nodes, actor_id, cur_m)
                or is_ancestor_or_self(nodes, actor_id, cur_a)
            )
            if not allowed:
                return 403, {"ok": False, "error": "FORBIDDEN"}

            dec = int(order_row["currency_decimals"])
            clauses = ["order_id = ?"]
            params: list[Any] = [order_id]
            if as_of_norm is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_norm)
            rows = conn.execute(
                f"SELECT * FROM refunds WHERE {' AND '.join(clauses)} ORDER BY id ASC", params
            ).fetchall()
            total = ZERO
            items = []
            for r in rows:
                total += to_dec(r["total_refund_to_customer"])
                items.append({
                    "refund_id": r["refund_id"],
                    "reason": r["reason"],
                    "total_refund_to_customer": fmt(r["total_refund_to_customer"], dec),
                    "status": r["status"],
                    "refunded_at": r["refunded_at_raw"],
                })
            return 200, {
                "ok": True,
                "order_id": order_id,
                "refund_count": len(items),
                "refunded_total": fmt(total, dec),
                "refunds": items,
            }

    # -------------------- #19 已完单追加骑手补贴 --------------------
    def adjust_delivery(self, order_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            adj_id = str(payload.get("adjustment_id") or "").strip()
            extra = to_dec(payload.get("extra_rider_payout"), "extra_rider_payout")
            p_ratio = to_dec(payload.get("platform_share_ratio", "1"), allow_none=True)
            a_ratio = to_dec(payload.get("agent_share_ratio", "0"), allow_none=True)
            reason = str(payload.get("reason") or "")
            occ_raw = raw_iso(payload.get("occurred_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), occ_raw)
            occ_norm = norm_iso(occ_raw)
            rec_norm = norm_iso(rec_raw)
            if not adj_id or extra <= ZERO or (p_ratio + a_ratio) != ONE:
                return 400, {"ok": False, "error": "INVALID_DELIVERY_ADJUSTMENT"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT adjustment_id FROM delivery_adjustments WHERE adjustment_id = ?", (adj_id,)
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id, "duplicate": True}

            order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if order_row is None:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
            if order_row["status"] != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}

            dec = int(order_row["currency_decimals"])
            extra_q = quantize(extra, dec)
            p_share = quantize(extra_q * p_ratio, dec)
            a_share = extra_q - p_share
            funds_pool = "PENDING" if order_row["funds_stage"] == "PENDING" else "SETTLED"
            period = resolve_open_period(conn, order_row["country"], period_of(occ_norm), rec_norm)
            entry_id = self._next_entry_id(conn)

            conn.execute(
                """
                INSERT INTO delivery_adjustments(
                    adjustment_id, order_id, extra_rider_payout,
                    platform_share_ratio, agent_share_ratio, reason, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (adj_id, order_id, fmt(extra_q, dec), fmt_rate(p_ratio), fmt_rate(a_ratio), reason, occ_norm, rec_norm),
            )
            conn.execute(
                """
                INSERT INTO ledger_entries(
                    entry_id, order_id, entry_type, period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                    funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                    explanation, released_at, ref_id, meta_json
                ) VALUES (?, ?, 'DELIVERY_ADJUSTMENT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id, order_id, period, order_row["country"], order_row["settlement_currency"],
                    order_row["store_id"], order_row["merchant_id_at_occurrence"],
                    order_row["agent_id_at_occurrence"], order_row["rider_id"],
                    fmt(ZERO, dec), fmt(-p_share, dec), fmt(-a_share, dec), fmt(extra_q, dec),
                    fmt(ZERO, dec), fmt(ZERO, dec),
                    funds_pool, occ_norm, occ_raw, rec_norm, rec_raw,
                    f"Delivery adjustment: {reason}" if reason else "Delivery adjustment",
                    rec_norm if funds_pool == "SETTLED" else None,
                    adj_id, json.dumps({"adjustment_id": adj_id}, ensure_ascii=False),
                ),
            )
            return 200, {"ok": True, "adjustment_id": adj_id, "order_id": order_id}

    # -------------------- #20 立案发起投诉争议冻结 --------------------
    def open_dispute(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            dispute_id = str(payload.get("dispute_id") or "").strip()
            order_id = str(payload.get("order_id") or "").strip() or None
            merchant_id = str(payload.get("merchant_id") or "").strip()
            freeze_amt = to_dec(payload.get("freeze_amount"), "freeze_amount")
            currency = str(payload.get("currency") or "").strip().upper()
            reason = str(payload.get("reason") or "")
            open_raw = raw_iso(payload.get("opened_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), open_raw)
            open_norm = norm_iso(open_raw)
            rec_norm = norm_iso(rec_raw)
            if not dispute_id or not merchant_id or not currency or freeze_amt < ZERO:
                return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT status, freeze_amount, currency FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if existing is not None:
                dec = get_currency_decimals(conn, existing["currency"])
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "status": existing["status"],
                    "frozen_amount": fmt(existing["freeze_amount"], dec) if existing["status"] == "OPEN" else fmt(ZERO, dec),
                    "duplicate": True,
                }
            dec = get_currency_decimals(conn, currency)
            agent_id = ""
            if order_id:
                orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
                if orow:
                    liab_m, liab_a = resolve_liability_owner(conn, orow, open_norm)
                    merchant_id = liab_m
                    agent_id = liab_a or ""
            if not agent_id:
                nodes = get_org_snapshot(conn, at=open_norm)
                mnode = nodes.get(merchant_id)
                if mnode and mnode.get("parent_id"):
                    agent_id = mnode["parent_id"]

            conn.execute(
                """
                INSERT INTO disputes(
                    dispute_id, order_id, merchant_id, agent_id, currency,
                    freeze_amount, reason, status,
                    opened_at, opened_at_raw, opened_recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?)
                """,
                (
                    dispute_id, order_id, merchant_id, agent_id, currency,
                    fmt(freeze_amt, dec), reason, open_norm, open_raw, rec_norm,
                ),
            )
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "status": "OPEN",
                "frozen_amount": fmt(freeze_amt, dec),
            }

    # -------------------- #21 仲裁结案与责任扣罚 --------------------
    def resolve_dispute(self, dispute_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            verdict = str(payload.get("verdict") or "").strip().upper()
            penalty = to_dec(payload.get("penalty_total", "0"), allow_none=True)
            m_ratio = to_dec(payload.get("merchant_penalty_ratio", "1"), allow_none=True)
            occ_raw = raw_iso(payload.get("occurred_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), occ_raw)
            occ_norm = norm_iso(occ_raw)
            rec_norm = norm_iso(rec_raw)
            if verdict not in _VALID_VERDICTS or penalty < ZERO or m_ratio < ZERO or m_ratio > ONE:
                return 400, {"ok": False, "error": "INVALID_RESOLVE_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            drow = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if drow is None:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if drow["status"] == "RESOLVED":
                return 200, {
                    "ok": True,
                    "dispute_id": dispute_id,
                    "status": "RESOLVED",
                    "verdict": drow["verdict"],
                    "duplicate": True,
                }

            dec = get_currency_decimals(conn, drow["currency"])
            pen_q = quantize(penalty, dec)
            country = ""
            store_id = None
            agent_id = drow["agent_id"]
            if drow["order_id"]:
                orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (drow["order_id"],)).fetchone()
                if orow:
                    country = orow["country"]
                    store_id = orow["store_id"]
                    liab_m, liab_a = resolve_liability_owner(conn, orow, occ_norm)
                    liab_merchant_id = liab_m
                    agent_id = liab_a or agent_id
                else:
                    liab_merchant_id = drow["merchant_id"]
            else:
                liab_merchant_id = drow["merchant_id"]
            if not country:
                nodes = get_org_snapshot(conn, at=occ_norm)
                country = (nodes.get(liab_merchant_id, {}).get("country") or "DE")

            conn.execute(
                """
                UPDATE disputes SET
                    status = 'RESOLVED', verdict = ?, penalty_total = ?,
                    merchant_penalty_ratio = ?, resolved_at = ?, resolved_at_raw = ?, resolved_recorded_at = ?
                WHERE dispute_id = ?
                """,
                (verdict, fmt(pen_q, dec), fmt_rate(m_ratio), occ_norm, occ_raw, rec_norm, dispute_id),
            )

            check_stage_fault("FAIL_MID_SETTLEMENT")

            if verdict != "DISMISS" and pen_q > ZERO:
                if verdict == "MERCHANT_PENALTY":
                    m_pen = pen_q
                    a_pen = ZERO
                else:
                    m_pen = quantize(pen_q * m_ratio, dec)
                    a_pen = pen_q - m_pen
                entry_id = self._next_entry_id(conn)
                conn.execute(
                    """
                    INSERT INTO ledger_entries(
                        entry_id, order_id, entry_type, period, country, currency,
                        store_id, merchant_id, agent_id, rider_id,
                        merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                        funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                        explanation, ref_id, meta_json
                    ) VALUES (?, ?, 'DISPUTE_PENALTY', ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id, drow["order_id"], resolve_open_period(conn, country, period_of(occ_norm), rec_norm), country, drow["currency"],
                        store_id, liab_merchant_id, agent_id,
                        fmt(-m_pen, dec), fmt(pen_q, dec), fmt(-a_pen, dec),
                        fmt(ZERO, dec), fmt(ZERO, dec), fmt(ZERO, dec),
                        occ_norm, occ_raw, rec_norm, rec_raw,
                        f"Dispute resolved ({verdict})", dispute_id,
                        json.dumps({"dispute_id": dispute_id, "verdict": verdict}, ensure_ascii=False),
                    ),
                )

            return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}

    # -------------------- #22 查询争议详情 --------------------
    def get_dispute(self, dispute_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            drow = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
            if drow is None:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if as_of_norm is not None and drow["opened_recorded_at"] > as_of_norm:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            if not is_ancestor_or_self(nodes, actor_id, drow["merchant_id"]) and actor_id != drow["agent_id"]:
                return 403, {"ok": False, "error": "FORBIDDEN"}

            dec = get_currency_decimals(conn, drow["currency"])
            if as_of_norm is not None:
                is_resolved = drow["resolved_recorded_at"] is not None and drow["resolved_recorded_at"] <= as_of_norm
            else:
                is_resolved = drow["status"] == "RESOLVED"
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": drow["order_id"],
                "merchant_id": drow["merchant_id"],
                "currency": drow["currency"],
                "status": "RESOLVED" if is_resolved else "OPEN",
                "verdict": drow["verdict"] if is_resolved else None,
                "frozen_amount": fmt(ZERO if is_resolved else drow["freeze_amount"], dec),
                "penalty_total": fmt(drow["penalty_total"] if is_resolved else ZERO, dec),
            }

    # -------------------- #23 扣收商家增值服务费 --------------------
    def charge_value_added(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            charge_id = str(payload.get("charge_id") or "").strip()
            merchant_id = str(payload.get("merchant_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            currency = str(payload.get("currency") or "").strip().upper()
            service_type = str(payload.get("service_type") or "VAS").strip()
            amount_ex = to_dec(payload.get("amount_ex_tax"), "amount_ex_tax")
            tax_rate = to_dec(payload.get("tax_rate", "0"), allow_none=True)
            occ_raw = raw_iso(payload.get("occurred_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), occ_raw)
            occ_norm = norm_iso(occ_raw)
            rec_norm = norm_iso(rec_raw)
            if not charge_id or not merchant_id or not country or not currency or amount_ex < ZERO or tax_rate < ZERO:
                return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT total_charged, debt_incurred, currency FROM value_added_charges WHERE charge_id = ?",
                (charge_id,),
            ).fetchone()
            if existing is not None:
                dec = get_currency_decimals(conn, existing["currency"])
                return 200, {
                    "ok": True,
                    "charge_id": charge_id,
                    "total_charged": fmt(existing["total_charged"], dec),
                    "debt_incurred": fmt(existing["debt_incurred"], dec),
                    "duplicate": True,
                }

            dec = get_currency_decimals(conn, currency)
            amt_ex_q = quantize(amount_ex, dec)
            tax_q = quantize(amt_ex_q * tax_rate, dec)
            total_q = amt_ex_q + tax_q

            old_debt = get_merchant_debt_and_equity(conn, merchant_id, currency)["debt_balance"]
            nodes = get_org_snapshot(conn, at=occ_norm)
            agent_id = nodes.get(merchant_id, {}).get("parent_id") or ""
            entry_id = self._next_entry_id(conn)

            conn.execute(
                """
                INSERT INTO ledger_entries(
                    entry_id, order_id, entry_type, period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                    funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                    explanation, ref_id, meta_json
                ) VALUES (?, NULL, 'VALUE_ADDED_FEE', ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    entry_id, resolve_open_period(conn, country, period_of(occ_norm), rec_norm), country, currency, merchant_id, agent_id,
                    fmt(-total_q, dec), fmt(amt_ex_q, dec), fmt(ZERO, dec), fmt(ZERO, dec),
                    fmt(tax_q, dec), fmt(ZERO, dec),
                    occ_norm, occ_raw, rec_norm, rec_raw,
                    f"Value-added service fee ({service_type})", charge_id,
                    json.dumps({"charge_id": charge_id, "service_type": service_type}, ensure_ascii=False),
                ),
            )
            new_debt = get_merchant_debt_and_equity(conn, merchant_id, currency)["debt_balance"]
            debt_incurred = max(ZERO, new_debt - old_debt)

            conn.execute(
                """
                INSERT INTO value_added_charges(
                    charge_id, merchant_id, country, currency, service_type,
                    amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
                    occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    charge_id, merchant_id, country, currency, service_type,
                    fmt(amt_ex_q, dec), fmt_rate(tax_rate), fmt(tax_q, dec),
                    fmt(total_q, dec), fmt(debt_incurred, dec), occ_norm, rec_norm,
                ),
            )
            return 200, {
                "ok": True,
                "charge_id": charge_id,
                "total_charged": fmt(total_q, dec),
                "debt_incurred": fmt(debt_incurred, dec),
            }

    # -------------------- #24 穿仓欠款主动追偿冲抵 --------------------
    def clawback_debt(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            clawback_id = str(payload.get("clawback_id") or "").strip()
            merchant_id = str(payload.get("merchant_id") or "").strip()
            currency = str(payload.get("currency") or "").strip().upper()
            rec_raw = raw_iso(payload.get("recorded_at"), now_iso())
            rec_norm = norm_iso(rec_raw)
            if not clawback_id or not merchant_id or not currency:
                return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?", (clawback_id,)
            ).fetchone()
            dec = get_currency_decimals(conn, currency)
            if existing is not None:
                return 200, {
                    "ok": True,
                    "clawback_id": clawback_id,
                    "merchant_id": merchant_id,
                    "recovered_amount": fmt(existing["recovered_amount"], dec),
                    "remaining_debt": fmt(existing["remaining_debt"], dec),
                    "duplicate": True,
                }

            old_debt = get_merchant_debt_and_equity(conn, merchant_id, currency)["debt_balance"]
            if old_debt > ZERO:
                # 将该商家名下已满担保期的待结算单立即结转释放以冲抵欠款
                matured = conn.execute(
                    """
                    SELECT order_id FROM orders
                    WHERE merchant_id_at_occurrence = ? AND settlement_currency = ?
                      AND funds_stage = 'PENDING' AND release_eligible_at IS NOT NULL AND release_eligible_at <= ?
                    """,
                    (merchant_id, currency, rec_norm),
                ).fetchall()
                order_ids = [r["order_id"] for r in matured]
                if order_ids:
                    ph = ",".join("?" for _ in order_ids)
                    conn.execute(
                        f"UPDATE orders SET funds_stage = 'RELEASED', release_id = ?, released_at = ? WHERE order_id IN ({ph})",
                        [clawback_id, rec_norm, *order_ids],
                    )
                    conn.execute(
                        f"UPDATE ledger_entries SET funds_pool = 'SETTLED', release_id = ?, released_at = ? WHERE order_id IN ({ph}) AND funds_pool = 'PENDING'",
                        [clawback_id, rec_norm, *order_ids],
                    )

            new_debt = get_merchant_debt_and_equity(conn, merchant_id, currency)["debt_balance"]
            recovered = max(ZERO, old_debt - new_debt)

            conn.execute(
                """
                INSERT INTO debt_clawbacks(clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (clawback_id, merchant_id, currency, fmt(recovered, dec), fmt(new_debt, dec), rec_norm),
            )
            return 200, {
                "ok": True,
                "clawback_id": clawback_id,
                "merchant_id": merchant_id,
                "recovered_amount": fmt(recovered, dec),
                "remaining_debt": fmt(new_debt, dec),
            }

    # -------------------- #25 月度超额累进阶梯清算回补 --------------------
    def settle_brackets(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            settlement_id = str(payload.get("settlement_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            period = str(payload.get("period") or "").strip()
            sat_raw = raw_iso(payload.get("settled_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), sat_raw)
            sat_norm = norm_iso(sat_raw)
            rec_norm = norm_iso(rec_raw)
            if not settlement_id or not country or not period:
                return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLE_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT result_json FROM bracket_settlements WHERE settlement_id = ?", (settlement_id,)
            ).fetchone()
            if existing is not None:
                res = json.loads(existing["result_json"])
                res["duplicate"] = True
                return 200, res

            # 查找当期该国所有产生过完单佣金/退款的 (merchant_id, currency)
            groups = conn.execute(
                """
                SELECT DISTINCT merchant_id, currency FROM ledger_entries
                WHERE country = ? AND period = ? AND merchant_id IS NOT NULL AND merchant_id != ''
                  AND entry_type IN ('SETTLEMENT', 'REFUND', 'ADJUSTMENT')
                ORDER BY merchant_id ASC
                """,
                (country, period),
            ).fetchall()

            adjustments: list[dict[str, Any]] = []
            for grp in groups:
                mid = grp["merchant_id"]
                ccy = grp["currency"]
                dec = get_currency_decimals(conn, ccy)

                rows = conn.execute(
                    """
                    SELECT agent_id, commission_base_delta, platform_comm_delta, agent_comm_delta
                    FROM ledger_entries
                    WHERE merchant_id = ? AND country = ? AND period = ? AND currency = ?
                      AND entry_type IN ('SETTLEMENT', 'REFUND', 'ADJUSTMENT')
                    """,
                    (mid, country, period, ccy),
                ).fetchall()
                final_gmv = max(ZERO, sum((to_dec(r["commission_base_delta"]) for r in rows), ZERO))
                actual_p = sum((to_dec(r["platform_comm_delta"]) for r in rows), ZERO)
                actual_a = sum((to_dec(r["agent_comm_delta"]) for r in rows), ZERO)
                agent_id = next((r["agent_id"] for r in rows if r["agent_id"]), "")

                # 解析该商家当期生效的阶梯规则（专属协议 > 国家规则）
                ctr = resolve_contract_override(conn, None, mid, sat_norm, as_of=rec_norm)
                if ctr is not None and ctr["commission_tiers"]:
                    tiers = ctr["commission_tiers"]
                else:
                    rule = get_active_rule(conn, country, sat_norm, as_of=rec_norm)
                    if rule is None:
                        last_ord = conn.execute(
                            "SELECT rule_id_used FROM orders WHERE merchant_id_at_occurrence = ? AND country = ? AND period = ? ORDER BY completed_at DESC LIMIT 1",
                            (mid, country, period),
                        ).fetchone()
                        rule = get_rule_by_id(conn, last_ord["rule_id_used"]) if last_ord else None
                    tiers = rule["commission_tiers"] if rule else []

                if not tiers:
                    continue

                exp_p_raw, exp_a_raw = progressive_fee_cumulative(tiers, final_gmv)
                exp_p = quantize(exp_p_raw, dec)
                exp_a = quantize(exp_a_raw, dec)
                delta_p = exp_p - actual_p
                delta_a = exp_a - actual_a
                delta_m = -(delta_p + delta_a)

                if delta_p != ZERO or delta_a != ZERO:
                    entry_id = self._next_entry_id(conn)
                    target_period = resolve_open_period(conn, country, period, rec_norm)
                    conn.execute(
                        """
                        INSERT INTO ledger_entries(
                            entry_id, order_id, entry_type, period, country, currency,
                            store_id, merchant_id, agent_id, rider_id,
                            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                            funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                            explanation, ref_id,
                            commission_base_delta, platform_comm_delta, agent_comm_delta, meta_json
                        ) VALUES (?, NULL, 'ADJUSTMENT', ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, '0', '0', '0', 'SETTLED', ?, ?, ?, ?, ?, ?, '0', ?, ?, ?)
                        """,
                        (
                            entry_id, target_period, country, ccy, mid, agent_id,
                            fmt(delta_m, dec), fmt(delta_p, dec), fmt(delta_a, dec),
                            sat_norm, sat_raw, rec_norm, rec_raw,
                            f"Monthly progressive bracket reconciliation ({period})", settlement_id,
                            fmt(delta_p, dec), fmt(delta_a, dec),
                            json.dumps({
                                "settlement_id": settlement_id,
                                "final_gmv": fmt(final_gmv, dec),
                                "expected_platform_comm": fmt(exp_p, dec),
                                "expected_agent_comm": fmt(exp_a, dec),
                            }, ensure_ascii=False),
                        ),
                    )
                    adjustments.append({
                        "merchant_id": mid,
                        "currency": ccy,
                        "delta_merchant_net": fmt(delta_m, dec),
                        "delta_platform_net": fmt(delta_p, dec),
                        "delta_agent_net": fmt(delta_a, dec),
                    })

            result = {
                "ok": True,
                "settlement_id": settlement_id,
                "period": period,
                "adjusted_merchants_count": len(adjustments),
                "adjustments": adjustments,
            }
            conn.execute(
                """
                INSERT INTO bracket_settlements(settlement_id, country, period, settled_at, recorded_at, result_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (settlement_id, country, period, sat_norm, rec_norm, json.dumps(result, ensure_ascii=False)),
            )
            return 200, result

    # -------------------- #26 组织视角账本汇总查询 --------------------
    def get_org_ledger(self, org_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        period = (query.get("period") or "").strip() or None
        mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            if org_id != "HQ" and org_id not in nodes:
                return 404, {"ok": False, "error": "ORG_NOT_FOUND"}
            if not is_ancestor_or_self(nodes, actor_id, org_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            subtree: set[str] = {org_id}
            if org_id == "HQ":
                subtree.update(nodes.keys())
            else:
                changed = True
                while changed:
                    changed = False
                    for nid, n in nodes.items():
                        if nid not in subtree and n.get("parent_id") in subtree:
                            subtree.add(nid)
                            changed = True

            clauses: list[str] = []
            params: list[Any] = []
            if period:
                clauses.append("period = ?")
                params.append(period)
            if as_of_norm is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_norm)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            all_rows = conn.execute(
                f"SELECT * FROM ledger_entries {where} ORDER BY id ASC", params
            ).fetchall()

            store_current_cache: dict[str, tuple[str, str]] = {}

            def matches_org(r: sqlite3.Row) -> bool:
                if org_id == "HQ":
                    return True
                if mode == "CURRENT" and r["store_id"]:
                    sid = r["store_id"]
                    if sid not in store_current_cache:
                        cm, ca = "", ""
                        vis: set[str] = set()
                        cur = sid
                        while cur and cur not in vis:
                            vis.add(cur)
                            nd = nodes.get(cur)
                            if not nd:
                                break
                            if nd["node_type"] == "MERCHANT" and not cm:
                                cm = nd["node_id"]
                            elif nd["node_type"] == "AGENT" and not ca:
                                ca = nd["node_id"]
                            cur = nd["parent_id"]
                        store_current_cache[sid] = (cm, ca)
                    cm, ca = store_current_cache[sid]
                    return sid in subtree or cm in subtree or ca in subtree
                return (
                    (r["store_id"] in subtree)
                    or (r["merchant_id"] in subtree)
                    or (r["agent_id"] in subtree)
                )

            totals: dict[str, dict[str, Decimal]] = {}
            entries_out: list[dict[str, Any]] = []
            for r in all_rows:
                if not matches_org(r):
                    continue
                ccy = r["currency"]
                dec = get_currency_decimals(conn, ccy)
                bucket = totals.setdefault(ccy, {
                    "merchant_delta": ZERO,
                    "platform_delta": ZERO,
                    "agent_delta": ZERO,
                    "rider_delta": ZERO,
                    "tax_delta": ZERO,
                    "customer_cash_delta": ZERO,
                })
                for k in bucket:
                    bucket[k] += to_dec(r[k])
                entries_out.append({
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "period": r["period"],
                    "currency": ccy,
                    "store_id": r["store_id"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "merchant_delta": fmt(r["merchant_delta"], dec),
                    "platform_delta": fmt(r["platform_delta"], dec),
                    "agent_delta": fmt(r["agent_delta"], dec),
                    "rider_delta": fmt(r["rider_delta"], dec),
                    "tax_delta": fmt(r["tax_delta"], dec),
                    "customer_cash_delta": fmt(r["customer_cash_delta"], dec),
                    "occurred_at": r["occurred_at_raw"],
                    "recorded_at": r["recorded_at_raw"],
                })

            totals_fmt: dict[str, dict[str, str]] = {}
            for ccy, b in totals.items():
                dec = get_currency_decimals(conn, ccy)
                totals_fmt[ccy] = {k: fmt(v, dec) for k, v in b.items()}

            return 200, {
                "ok": True,
                "org_id": org_id,
                "attribution_mode": mode,
                "entry_count": len(entries_out),
                "totals_by_currency": totals_fmt,
                "entries": entries_out,
            }

    # -------------------- #27 骑手收入对账单查询 --------------------
    def get_rider_statement(self, rider_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        currency = (query.get("currency") or "").strip().upper() or None
        period = (query.get("period") or "").strip() or None
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            rider = get_rider(conn, rider_id, at=as_of_norm, as_of=as_of_norm)
            allowed = (
                actor_id == "HQ"
                or actor_id == rider_id
                or (rider.get("agent_id") and is_ancestor_or_self(nodes, actor_id, rider["agent_id"]))
            )
            if not allowed:
                return 403, {"ok": False, "error": "FORBIDDEN"}

            clauses = ["rider_id = ?"]
            params: list[Any] = [rider_id]
            if currency:
                clauses.append("currency = ?")
                params.append(currency)
            if period:
                clauses.append("period = ?")
                params.append(period)
            if as_of_norm is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_norm)

            rows = conn.execute(
                f"SELECT order_id, entry_type, rider_delta, currency, funds_pool, released_at FROM ledger_entries WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()

            eff_ccy = currency or (rows[0]["currency"] if rows else "EUR")
            dec = get_currency_decimals(conn, eff_ccy)
            pending_bal = ZERO
            settled_bal = ZERO
            completed_orders: set[str] = set()
            cancelled_comp_orders: set[str] = set()

            for r in rows:
                val = to_dec(r["rider_delta"])
                if as_of_norm is not None:
                    is_settled = r["funds_pool"] == "SETTLED" and (r["released_at"] is None or r["released_at"] <= as_of_norm)
                else:
                    is_settled = r["funds_pool"] == "SETTLED"
                if is_settled:
                    settled_bal += val
                else:
                    pending_bal += val
                if r["entry_type"] == "SETTLEMENT" and r["order_id"]:
                    completed_orders.add(r["order_id"])
                elif r["entry_type"] == "CANCEL_SETTLEMENT" and r["order_id"] and val > ZERO:
                    cancelled_comp_orders.add(r["order_id"])

            return 200, {
                "ok": True,
                "rider_id": rider_id,
                "currency": eff_ccy,
                "pending_balance": fmt(pending_bal, dec),
                "settled_balance": fmt(settled_bal, dec),
                "total_earned": fmt(pending_bal + settled_bal, dec),
                "completed_orders_count": len(completed_orders),
                "cancelled_comp_count": len(cancelled_comp_orders),
            }

    # -------------------- #28 商家月度税务与发票预览单 --------------------
    def get_merchant_invoice_preview(self, merchant_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        period = (query.get("period") or "").strip()
        currency = (query.get("currency") or "").strip().upper()
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            nodes = get_org_snapshot(conn, at=as_of_norm, as_of=as_of_norm)
            if not is_ancestor_or_self(nodes, actor_id, merchant_id):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            dec = get_currency_decimals(conn, currency or "EUR")
            clauses = ["merchant_id = ?"]
            params: list[Any] = [merchant_id]
            if period:
                clauses.append("period = ?")
                params.append(period)
            if currency:
                clauses.append("currency = ?")
                params.append(currency)
            if as_of_norm is not None:
                clauses.append("recorded_at <= ?")
                params.append(as_of_norm)

            rows = conn.execute(
                f"SELECT * FROM ledger_entries WHERE {' AND '.join(clauses)} ORDER BY id ASC",
                params,
            ).fetchall()

            gross_cust = ZERO
            total_tax = ZERO
            vas_ex_tax = ZERO
            vas_tax = ZERO
            net_merch_rev = ZERO
            tax_by_cat: dict[str, Decimal] = {}

            for r in rows:
                etype = r["entry_type"]
                net_merch_rev += to_dec(r["merchant_delta"])
                if etype == "VALUE_ADDED_FEE":
                    vas_ex_tax += to_dec(r["platform_delta"])
                    vas_tax += to_dec(r["tax_delta"])
                elif etype in ("SETTLEMENT", "CANCEL_SETTLEMENT"):
                    gross_cust += to_dec(r["customer_cash_delta"])
                    total_tax += to_dec(r["tax_delta"])
                    if r["order_id"]:
                        orow = conn.execute(
                            "SELECT tax_breakdown_json FROM orders WHERE order_id = ?", (r["order_id"],)
                        ).fetchone()
                        if orow:
                            tb = json.loads(orow["tax_breakdown_json"] or "{}")
                            for cat, v in tb.items():
                                tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) + to_dec(v)
                elif etype == "REFUND":
                    gross_cust += to_dec(r["customer_cash_delta"])
                    total_tax += to_dec(r["tax_delta"])
                    if r["ref_id"]:
                        rrow = conn.execute(
                            "SELECT tax_breakdown_json FROM refunds WHERE refund_id = ?", (r["ref_id"],)
                        ).fetchone()
                        if rrow:
                            tb = json.loads(rrow["tax_breakdown_json"] or "{}")
                            for cat, v in tb.items():
                                tax_by_cat[cat] = tax_by_cat.get(cat, ZERO) - to_dec(v)

            return 200, {
                "ok": True,
                "merchant_id": merchant_id,
                "period": period,
                "currency": currency,
                "gross_customer_paid": fmt(gross_cust, dec),
                "total_tax": fmt(total_tax, dec),
                "tax_by_category": format_tax_breakdown(tax_by_cat, dec),
                "value_added_fees_ex_tax": fmt(vas_ex_tax, dec),
                "value_added_tax": fmt(vas_tax, dec),
                "net_merchant_revenue": fmt(net_merch_rev, dec),
            }
