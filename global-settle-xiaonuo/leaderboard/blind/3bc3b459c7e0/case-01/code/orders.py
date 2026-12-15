# -*- coding: utf-8 -*-
"""订单生命周期：创建、完单结算、分阶段取消、乱序事件暂存汇合与订单解释。"""
from __future__ import annotations

from common import ApiError, dumps, loads, month_of, now_iso, parse_time
from db import DatabaseManager, check_stage_fault
from money import AmountError, ZERO, allocate_proportional, dec, fmt, from_minor, quant, to_minor
from orgs import OrgService
from pricing import (compute_cancellation, compute_completion,
                     expected_customer_paid, quote_order)
from rules import RuleService

CANCEL_STAGES = {"BEFORE_ACCEPT", "PREPARING", "RIDER_PICKED_UP"}
FAULT_PARTIES = {"CUSTOMER", "MERCHANT", "PLATFORM"}


class OrderService:
    def __init__(self, db: DatabaseManager, orgs: OrgService, accounts, rules: RuleService,
                 campaigns=None, contracts=None, refunds=None, fx=None) -> None:
        self.db = db
        self.orgs = orgs
        self.accounts = accounts
        self.rules = rules
        self.campaigns = campaigns
        self.contracts = contracts
        self.refunds = refunds
        self.fx = fx

    # ------------------------------------------------------------------ 创建
    def create_order(self, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        order_id = str(payload.get("order_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        store_id = str(payload.get("store_id") or "").strip()
        if not event_id or not order_id or not country or not store_id:
            raise ApiError(400, "INVALID_ARGUMENT", "event_id/order_id/country/store_id 必填")
        ordered_at = str(payload.get("ordered_at") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        lines = payload.get("lines")
        delivery = payload.get("delivery_pricing") or {}
        if not isinstance(delivery, dict):
            raise ApiError(400, "INVALID_ARGUMENT", "delivery_pricing 必须是对象")
        order_currency = str(payload.get("order_currency") or "").strip().upper()

        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM orders WHERE event_id=?", (event_id,)).fetchone()
            if dup is None:
                dup = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if dup is not None:
                return 200, {"ok": True, "order_id": dup["order_id"],
                             "duplicate": True, "status": dup["status"]}

            store = self.orgs.get_node(conn, store_id)
            if store is None:
                raise ApiError(404, "STORE_NOT_FOUND", f"门店不存在: {store_id}")
            if store["node_type"] != "STORE":
                raise ApiError(400, "NOT_A_STORE", f"{store_id} 不是门店")
            status = self.orgs.store_status_at(conn, store_id, ordered_at)
            if status in ("PAUSED", "CLOSED"):
                raise ApiError(409, "STORE_NOT_ACTIVE", f"门店当前状态 {status} 不可接单")

            merchant_id, agent_id = self.orgs.merchant_agent_of_store_at(conn, store_id, ordered_at)
            if not merchant_id:
                raise ApiError(400, "ORG_ATTRIBUTION_MISSING", "门店缺少 MERCHANT 祖先")
            rule = self.rules.rule_snapshot_for_order(conn, country, ordered_at)
            if self.contracts is not None:
                rule = self.contracts.apply_override(conn, rule, store_id, merchant_id, ordered_at)
            decimals = int(rule["currency_decimals"])

            # 联合券解析：校验活动有效期、单次核销状态与预算池硬上限
            coupon_specs = []
            if self.campaigns is not None and payload.get("coupons"):
                base_quote = quote_order(rule, lines, payload.get("tax_charged"), delivery, [])
                coupon_specs = self.campaigns.resolve_coupons(
                    conn, payload.get("coupons"), ordered_at, base_quote["goods_customer_total"])

            # 金额合法性 + 顾客实付校验（含税/价外税逐行核算 + 券分摊）
            try:
                expected = expected_customer_paid(rule, lines, payload.get("tax_charged"), delivery, coupon_specs)
                paid = quant(dec(payload.get("customer_paid"), "customer_paid"), decimals)
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if paid != expected:
                raise ApiError(400, "AMOUNT_MISMATCH",
                               f"customer_paid={paid} 与按规则计算应收 {expected} 不一致")

            quote = quote_order(rule, lines, payload.get("tax_charged"), delivery, coupon_specs)
            fx_rate = payload.get("fx_rate")
            rate = None
            cross_currency = bool(order_currency and order_currency != rule["settlement_currency"])
            if cross_currency or fx_rate not in (None, ""):
                if fx_rate not in (None, ""):
                    try:
                        rate = dec(fx_rate, "fx_rate")
                    except AmountError as e:
                        raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
                else:
                    if self.fx is None:
                        raise ApiError(400, "FX_RATE_NOT_FOUND", "跨币种订单缺少汇率服务")
                    rate = self.fx.rate_for_order(conn, order_currency, rule["settlement_currency"],
                                                  ordered_at[:10], as_of=recorded_at)
                    if rate is None:
                        raise ApiError(400, "FX_RATE_NOT_FOUND",
                                       f"{order_currency}/{rule['settlement_currency']} 无可用牌价")
                if rate <= 0:
                    raise ApiError(400, "INVALID_AMOUNT", "fx_rate 必须为正")
            if rate is None:
                rate = dec("1")

            gmv_net = quant(quote["commission_base"] * rate, decimals)
            rider_id = str(payload.get("rider_id") or "").strip() or None
            fee_orig = quant(dec(delivery.get("customer_delivery_fee", "0"), "customer_delivery_fee"), decimals)

            conn.execute(
                "INSERT INTO orders(order_id, event_id, channel, country, store_id, rider_id, order_currency, "
                "lines, tax_charged, coupons, delivery_pricing, customer_paid, fx_rate, ordered_at, recorded_at, "
                "status, rule_id, rule_snapshot, settlement_currency, currency_decimals, fx_rate_used, "
                "gmv_net_minor, merchant_id_at_occurrence, agent_id_at_occurrence, funds_stage, created_seq, "
                "line_details, coupon_specs, goods_gross_original, goods_net_original, tax_total_original, "
                "discount_total_original, platform_subsidy_original, agent_subsidy_original, "
                "merchant_discount_original, customer_delivery_fee_original, contract_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, event_id, payload.get("channel"), country, store_id, rider_id, order_currency,
                 dumps(lines), payload.get("tax_charged"), dumps(payload.get("coupons") or []),
                 dumps(delivery), fmt(paid, decimals), fx_rate, ordered_at, recorded_at, "CREATED",
                 rule["rule_id"], dumps(rule), rule["settlement_currency"], decimals,
                 str(rate), to_minor(gmv_net, decimals), merchant_id, agent_id, "NONE",
                 conn.execute("SELECT COALESCE(MAX(rowid), 0) + 1 AS n FROM orders").fetchone()["n"],
                 dumps(quote["line_details"]), dumps(coupon_specs), fmt(quote["goods_gross"], decimals),
                 fmt(quote["goods_net"], decimals), fmt(quote["tax_total"], decimals),
                 fmt(quote["total_discount"], decimals), fmt(quote["platform_subsidy"], decimals),
                 fmt(quote["agent_subsidy"], decimals), fmt(quote["merchant_discount"], decimals),
                 fmt(fee_orig * rate, decimals), rule.get("contract_id")),
            )
            if coupon_specs and self.campaigns is not None:
                self.campaigns.consume_coupons(conn, coupon_specs, order_id, ordered_at)
            order = dict(conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone())

            # 乱序先到的 complete/cancel 事件在此自动汇合
            final_order = self._drain_pending_events(conn, order)
        return 200, {"ok": True, "order_id": order_id, "duplicate": False,
                     "status": final_order["status"]}

    # ------------------------------------------------------------------ 完单
    def complete_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ApiError(400, "INVALID_ARGUMENT", "event_id 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM order_events WHERE event_id=?", (event_id,)).fetchone()
            if dup is not None:
                if dup["status"] == "PENDING":
                    return 202, {"ok": True, "order_id": order_id, "duplicate": True,
                                 "status": "PENDING_CREATE"}
                resp = loads(dup["response"], {}) or {}
                resp = dict(resp)
                resp["duplicate"] = True
                return 200, resp
            row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row is None:
                self._stash_event(conn, event_id, order_id, "COMPLETE", payload,
                                  payload.get("completed_at"))
                return 202, {"ok": True, "order_id": order_id, "duplicate": False,
                             "status": "PENDING_CREATE"}
            order = dict(row)
            if order["status"] == "COMPLETED":
                raise ApiError(409, "ALREADY_COMPLETED", "订单已完单，不能重复结算")
            if order["status"] == "CANCELLED":
                raise ApiError(409, "ORDER_CANCELLED", "订单已取消，不能再完单")
            resp = self._apply_complete(conn, order, payload)
            conn.execute(
                "INSERT INTO order_events(event_id, order_id, event_type, payload, occurred_at, recorded_at, "
                "status, response, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, order_id, "COMPLETE", dumps(payload), payload.get("completed_at"),
                 payload.get("recorded_at"), "APPLIED", dumps(resp), now_iso()),
            )
        return 200, resp

    def _apply_complete(self, conn, order: dict, payload: dict) -> dict:
        rule = loads(order["rule_snapshot"], {}) or {}
        decimals = int(order["currency_decimals"])
        completed_at = str(payload.get("completed_at") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        rider_id = str(payload.get("rider_id") or order.get("rider_id") or "").strip() or None
        rider = self.orgs.rider_info_at(conn, rider_id, completed_at) if rider_id else {"tier": "STANDARD"}
        month = month_of(completed_at)
        cumulative_minor = self._month_gmv_minor(conn, order["merchant_id_at_occurrence"], month, decimals)
        cumulative_before = from_minor(cumulative_minor, decimals)
        coupon_specs = loads(order.get("coupon_specs"), []) or []
        result = compute_completion(
            rule, loads(order["lines"], []), order.get("tax_charged"),
            loads(order["delivery_pricing"], {}) or {}, order["customer_paid"],
            cumulative_before, rider.get("tier", "STANDARD"), coupon_specs,
        )
        rate = dec(order.get("fx_rate_used") or "1")
        splits = result["splits"]
        tax_breakdown = result["tax_breakdown"]
        if rate != 1:
            splits, tax_breakdown = self._convert_splits(splits, tax_breakdown, rate, decimals)
        pending_nonzero = any(dec(splits[k]) != 0 for k in ("merchant_net", "agent_net", "rider_net"))
        funds_stage = "PENDING" if pending_nonzero else "RELEASED"
        conn.execute(
            "UPDATE orders SET status='COMPLETED', completed_at=?, splits=?, tax_breakdown=?, "
            "business_time=?, funds_stage=?, rider_id=COALESCE(?, rider_id), "
            "platform_commission_original=?, agent_commission_original=?, platform_delivery_original=?, "
            "rider_net_original=? WHERE order_id=?",
            (completed_at, dumps(splits), dumps(tax_breakdown), completed_at,
             funds_stage, rider_id,
             fmt(dec(result["platform_commission"]) * rate, decimals),
             fmt(dec(result["agent_commission"]) * rate, decimals),
             fmt(dec(result["platform_delivery"]) * rate, decimals),
             splits["rider_net"], order["order_id"]),
        )
        order = dict(conn.execute("SELECT * FROM orders WHERE order_id=?", (order["order_id"],)).fetchone())
        order["rider_id"] = rider_id
        check_stage_fault("FAIL_MID_SETTLEMENT")
        self.accounts.record_order_entry(
            conn, order, "SETTLEMENT", splits, completed_at, recorded_at,
            "Order completion settlement",
        )
        if self.refunds is not None:
            self.refunds.drain_pending(conn, order)
        return {
            "ok": True,
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "COMPLETED",
            "settlement_currency": order["settlement_currency"],
            "splits": splits,
        }

    # ------------------------------------------------------------------ 取消
    def cancel_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        event_id = str(payload.get("event_id") or "").strip()
        if not event_id:
            raise ApiError(400, "INVALID_ARGUMENT", "event_id 必填")
        stage = str(payload.get("stage") or "").strip().upper()
        fault = str(payload.get("fault_party") or "").strip().upper()
        if stage not in CANCEL_STAGES:
            raise ApiError(400, "INVALID_STAGE", f"非法 stage: {stage}")
        if fault not in FAULT_PARTIES:
            raise ApiError(400, "INVALID_FAULT_PARTY", f"非法 fault_party: {fault}")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM order_events WHERE event_id=?", (event_id,)).fetchone()
            if dup is not None:
                if dup["status"] == "PENDING":
                    return 202, {"ok": True, "order_id": order_id, "duplicate": True,
                                 "status": "PENDING_CREATE"}
                resp = dict(loads(dup["response"], {}) or {})
                resp["duplicate"] = True
                return 200, resp
            row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row is None:
                self._stash_event(conn, event_id, order_id, "CANCEL", payload, payload.get("cancelled_at"))
                return 202, {"ok": True, "order_id": order_id, "duplicate": False,
                             "status": "PENDING_CREATE"}
            order = dict(row)
            if order["status"] == "COMPLETED":
                raise ApiError(409, "ALREADY_COMPLETED", "订单已完单，不能再取消")
            if order["status"] == "CANCELLED":
                raise ApiError(409, "ALREADY_CANCELLED", "订单已取消")
            resp = self._apply_cancel(conn, order, payload)
            conn.execute(
                "INSERT INTO order_events(event_id, order_id, event_type, payload, occurred_at, recorded_at, "
                "status, response, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (event_id, order_id, "CANCEL", dumps(payload), payload.get("cancelled_at"),
                 payload.get("recorded_at"), "APPLIED", dumps(resp), now_iso()),
            )
        return 200, resp

    def _apply_cancel(self, conn, order: dict, payload: dict) -> dict:
        rule = loads(order["rule_snapshot"], {}) or {}
        decimals = int(order["currency_decimals"])
        cancelled_at = str(payload.get("cancelled_at") or now_iso())
        recorded_at = str(payload.get("recorded_at") or now_iso())
        stage = str(payload.get("stage") or "").upper()
        fault = str(payload.get("fault_party") or "").upper()
        rider_id = order.get("rider_id")
        rider = self.orgs.rider_info_at(conn, rider_id, cancelled_at) if rider_id else {"tier": "STANDARD"}
        month = month_of(cancelled_at)
        cumulative = from_minor(self._month_gmv_minor(conn, order["merchant_id_at_occurrence"], month, decimals),
                                decimals)
        coupon_specs = loads(order.get("coupon_specs"), []) or []
        result = compute_cancellation(
            rule, loads(order["lines"], []), order.get("tax_charged"),
            loads(order["delivery_pricing"], {}) or {}, stage, fault,
            cumulative, rider.get("tier", "STANDARD"), coupon_specs,
        )
        rate = dec(order.get("fx_rate_used") or "1")
        splits = result["splits"]
        tax_breakdown = result["tax_breakdown"]
        if rate != 1:
            splits, tax_breakdown = self._convert_splits(splits, tax_breakdown, rate, decimals)
        pending_nonzero = any(dec(splits[k]) != 0 for k in ("merchant_net", "agent_net", "rider_net"))
        funds_stage = "PENDING" if pending_nonzero else "RELEASED"
        conn.execute(
            "UPDATE orders SET status='CANCELLED', cancelled_at=?, cancel_stage=?, cancel_fault=?, "
            "splits=?, tax_breakdown=?, business_time=?, funds_stage=? WHERE order_id=?",
            (cancelled_at, stage, fault, dumps(splits), dumps(tax_breakdown), cancelled_at,
             funds_stage, order["order_id"]),
        )
        if (coupon_specs and stage == "BEFORE_ACCEPT" and dec(splits["customer_paid"]) == 0
                and self.campaigns is not None):
            # BEFORE_ACCEPT 全额无责取消：券退回可用并退还活动预算
            self.campaigns.refund_coupons_for_order(conn, order["order_id"], cancelled_at)
        check_stage_fault("FAIL_MID_SETTLEMENT")
        self.accounts.record_order_entry(
            conn, order, "CANCELLATION", splits, cancelled_at, recorded_at,
            f"Order cancellation settlement ({fault}/{stage})",
        )
        return {
            "ok": True,
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "CANCELLED",
            "settlement_currency": order["settlement_currency"],
            "splits": splits,
        }

    # ------------------------------------------------------------------ 骑手追加补贴
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = str(payload.get("adjustment_id") or "").strip()
        if not adjustment_id:
            raise ApiError(400, "INVALID_ARGUMENT", "adjustment_id 必填")
        with self.db.transaction() as conn:
            dup = conn.execute("SELECT * FROM delivery_adjustments WHERE adjustment_id=?",
                               (adjustment_id,)).fetchone()
            if dup is not None:
                resp = dict(loads(dup["response"], {}) or {})
                resp["duplicate"] = True
                return 200, resp
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
            if order["status"] != "COMPLETED":
                raise ApiError(409, "ORDER_NOT_COMPLETED", "仅已完单可追加骑手补贴")
            decimals = int(order["currency_decimals"] or 2)
            try:
                extra = quant(dec(payload.get("extra_rider_payout"), "extra_rider_payout"), decimals)
                p_ratio = dec(payload.get("platform_share_ratio", "0"), "platform_share_ratio")
                a_ratio = dec(payload.get("agent_share_ratio", "0"), "agent_share_ratio")
            except AmountError as e:
                raise ApiError(400, "INVALID_AMOUNT", str(e)) from None
            if extra <= 0:
                raise ApiError(400, "INVALID_AMOUNT", "extra_rider_payout 必须为正")
            if p_ratio < 0 or a_ratio < 0 or abs((p_ratio + a_ratio) - dec("1")) > dec("0.000001"):
                raise ApiError(400, "INVALID_RATIO", "platform/agent 分担比例之和必须为 1")
            platform_part = quant(extra * p_ratio, decimals)
            agent_part = quant(extra - platform_part, decimals)
            occurred = str(payload.get("occurred_at") or now_iso())
            recorded = str(payload.get("recorded_at") or now_iso())
            self.accounts.record_custom_entry(
                conn, entry_type="DELIVERY_ADJUSTMENT", order_id=order_id,
                currency=order["settlement_currency"], decimals=decimals,
                occurred_at=occurred, recorded_at=recorded,
                explanation=f"Delivery subsidy adjustment: {payload.get('reason') or ''}",
                merchant_id=order["merchant_id_at_occurrence"], agent_id=order["agent_id_at_occurrence"],
                rider_id=order["rider_id"], rider_delta=extra, platform_delta=-platform_part,
                agent_delta=-agent_part, customer_cash_delta=ZERO,
                extra={"adjustment_id": adjustment_id},
                order_funds_stage=order["funds_stage"],
            )
            resp = {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
            conn.execute(
                "INSERT INTO delivery_adjustments(adjustment_id, order_id, extra_rider_payout, "
                "platform_share_ratio, agent_share_ratio, reason, status, created_at, response) "
                "VALUES(?,?,?,?,?,?,'APPLIED',?,?)",
                (adjustment_id, order_id, str(extra), str(p_ratio), str(a_ratio),
                 payload.get("reason"), now_iso(), dumps(resp)),
            )
        return 200, resp

    # ------------------------------------------------------------------ 解释
    def explain_order(self, order_id: str, query: dict[str, str]) -> tuple[int, dict]:
        from db import get_actor_id
        actor = get_actor_id()
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if row is None:
                raise ApiError(404, "ORDER_NOT_FOUND", f"订单不存在: {order_id}")
            order = dict(row)
            rider_id = order.get("rider_id")
            allowed = self.orgs.can_view_entity_conn(conn, actor, order["store_id"]) or (
                rider_id and self.orgs.can_view_entity_conn(conn, actor, rider_id))
            if not allowed:
                raise ApiError(403, "FORBIDDEN")
            current_merchant, current_agent = self.orgs.merchant_agent_of_store(conn, order["store_id"])
            decimals = int(order["currency_decimals"] or 2)
            splits = loads(order["splits"], {}) or {}
            zero = fmt(ZERO, decimals)
            net_splits = {k: splits.get(k, zero) for k in
                          ("customer_paid", "merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount")}
            tax_breakdown = loads(order["tax_breakdown"], {}) or {}
            ledger_rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE order_id=? ORDER BY seq", (order_id,)
            ).fetchall()
            entries = []
            for le in ledger_rows:
                entries.append({
                    "entry_id": le["entry_id"],
                    "order_id": le["order_id"],
                    "entry_type": le["entry_type"],
                    "period": le["period"],
                    "currency": le["currency"],
                    "merchant_id": le["merchant_id"],
                    "agent_id": le["agent_id"],
                    "rider_id": le["rider_id"],
                    "merchant_delta": fmt(dec(le["merchant_delta"]), decimals),
                    "platform_delta": fmt(dec(le["platform_delta"]), decimals),
                    "agent_delta": fmt(dec(le["agent_delta"]), decimals),
                    "rider_delta": fmt(dec(le["rider_delta"]), decimals),
                    "tax_delta": fmt(dec(le["tax_delta"]), decimals),
                    "customer_cash_delta": fmt(dec(le["customer_cash_delta"]), decimals),
                    "occurred_at": le["occurred_at"],
                    "recorded_at": le["recorded_at"],
                    "explanation": le["explanation"],
                })
            try:
                fx_used = fmt(dec(order.get("fx_rate_used") or "1"), 4)
            except AmountError:
                fx_used = "1.0000"
            return 200, {
                "ok": True,
                "order_id": order_id,
                "status": order["status"],
                "funds_stage": order["funds_stage"],
                "as_of": query.get("as_of"),
                "settlement_currency": order["settlement_currency"],
                "fx_rate_used": fx_used,
                "rule_id_used": order["rule_id"],
                "attribution": {
                    "store_id": order["store_id"],
                    "merchant_id_at_occurrence": order["merchant_id_at_occurrence"],
                    "agent_id_at_occurrence": order["agent_id_at_occurrence"],
                    "current_merchant_id": current_merchant,
                    "current_agent_id": current_agent,
                },
                "tax_breakdown": tax_breakdown,
                "net_splits": net_splits,
                "ledger_entries": entries,
            }

    # ------------------------------------------------------------------ 内部
    def _stash_event(self, conn, event_id: str, order_id: str, event_type: str,
                     payload: dict, occurred_at: str | None) -> None:
        conn.execute(
            "INSERT INTO order_events(event_id, order_id, event_type, payload, occurred_at, recorded_at, "
            "status, created_at) VALUES(?,?,?,?,?,?,?,?)",
            (event_id, order_id, event_type, dumps(payload), occurred_at,
             payload.get("recorded_at"), "PENDING", now_iso()),
        )

    def _drain_pending_events(self, conn, order: dict) -> dict:
        events = conn.execute(
            "SELECT * FROM order_events WHERE order_id=? AND status='PENDING' "
            "ORDER BY COALESCE(occurred_at, created_at), created_at",
            (order["order_id"],),
        ).fetchall()
        final = order
        for ev in events:
            payload = loads(ev["payload"], {}) or {}
            try:
                if ev["event_type"] == "COMPLETE":
                    if final["status"] == "CREATED":
                        resp = self._apply_complete(conn, final, payload)
                    else:
                        resp = {"ok": True, "order_id": order["order_id"], "status": final["status"]}
                else:
                    if final["status"] == "CREATED":
                        resp = self._apply_cancel(conn, final, payload)
                    else:
                        resp = {"ok": True, "order_id": order["order_id"], "status": final["status"]}
                conn.execute(
                    "UPDATE order_events SET status='APPLIED', response=? WHERE event_id=?",
                    (dumps(resp), ev["event_id"]),
                )
            except ApiError as e:
                conn.execute(
                    "UPDATE order_events SET status='ERROR', error=? WHERE event_id=?",
                    (dumps(e.payload()), ev["event_id"]),
                )
            final = dict(conn.execute(
                "SELECT * FROM orders WHERE order_id=?", (order["order_id"],)
            ).fetchone())
        return final

    def _month_gmv_minor(self, conn, merchant_id: str | None, month: str | None,
                         decimals: int = 2) -> int:
        """当月已完单有效净成交额（扣除已退款净额），用于实时阶梯定位。"""
        if not merchant_id or not month:
            return 0
        rows = conn.execute(
            "SELECT gmv_net_minor, refunded_gmv_net FROM orders "
            "WHERE merchant_id_at_occurrence=? AND status='COMPLETED' AND substr(completed_at, 1, 7)=?",
            (merchant_id, month),
        ).fetchall()
        total = 0
        for row in rows:
            refunded = 0
            try:
                refunded = to_minor(dec(row["refunded_gmv_net"] or "0"), decimals)
            except AmountError:
                refunded = 0
            total += int(row["gmv_net_minor"] or 0) - refunded
        return total if total > 0 else 0

    def _convert_splits(self, splits: dict, tax_breakdown: dict, rate, decimals: int):
        """订单币种 -> 结算币种换算；商家项作为尾差承担方，保证五方守恒。"""
        paid = quant(dec(splits["customer_paid"]) * rate, decimals)
        converted = {}
        for key in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"):
            converted[key] = quant(dec(splits[key]) * rate, decimals)
        merchant = paid - sum((converted[k] for k in
                               ("platform_net", "agent_net", "rider_net", "tax_amount")), ZERO)
        converted["merchant_net"] = quant(merchant, decimals)
        converted["customer_paid"] = fmt(paid, decimals)
        for key in ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount"):
            converted[key] = fmt(converted[key], decimals)
        cats = list(tax_breakdown.keys())
        weights = [dec(tax_breakdown[c]) for c in cats]
        scaled = allocate_proportional(dec(converted["tax_amount"]), weights, decimals) if cats else []
        return converted, {c: fmt(v, decimals) for c, v in zip(cats, scaled)}
