# -*- coding: utf-8 -*-
"""Round 2 增量业务引擎：营销活动、优惠券、协议覆盖、售后退款、骑手补贴、
争议仲裁、增值服务费、穿仓欠款追偿与月度超额累进阶梯清算。

所有资金动作均落 ledger_entries 总账；余额由总账汇总推导，保证账实一致。
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from db import get_actor_id
from money import ZERO, fmt, quantize, to_decimal
import billing

REFUND_REASONS = ("ORDER_ABORTED", "FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY", "GOODWILL")
VERDICTS = ("DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY")


def _now_iso() -> str:
    from engine import _now_iso as _n
    return _n()


def _dumps(obj) -> str:
    from engine import _dumps as _d
    return _d(obj)


def _loads(value, default=None):
    from engine import _loads as _l
    return _l(value, default)


def parse_ts(value):
    from engine import parse_ts as _p
    return _p(value)


class GrowthEngine:
    def __init__(self, db, engine) -> None:
        self.db = db
        self.engine = engine

    # ------------------------------------------------------------------
    # 通用
    # ------------------------------------------------------------------
    def _merchant_balance_parts(self, conn, merchant_id, currency):
        return self.engine._sum_party(conn, merchant_id, currency, None)

    def _merchant_net(self, conn, merchant_id, currency) -> Decimal:
        pending, settled = self._merchant_balance_parts(conn, merchant_id, currency)
        return pending + settled

    # ------------------------------------------------------------------
    # #13 创建或更新联合营销活动池
    # ------------------------------------------------------------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = payload.get("campaign_id")
        if not campaign_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 campaign_id"}
        p = to_decimal(payload.get("platform_ratio"), ZERO)
        a = to_decimal(payload.get("agent_ratio"), ZERO)
        m = to_decimal(payload.get("merchant_ratio"), ZERO)
        if abs((p + a + m) - Decimal(1)) > Decimal("0.0001"):
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "三方出资比例合计必须为 1"}
        budget_cap = to_decimal(payload.get("budget_cap"), ZERO)
        decimals = 2
        allowed = payload.get("allowed_categories") or []
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            used = to_decimal(row["budget_used"], ZERO) if row else ZERO
            count = int(row["orders_count"]) if row else 0
            conn.execute(
                "INSERT INTO campaigns(campaign_id, country, currency, budget_cap, budget_used, orders_count, platform_ratio, "
                "agent_ratio, merchant_ratio, min_order_amount, allowed_categories, effective_from, effective_to, recorded_at, "
                "created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(campaign_id) DO UPDATE SET "
                "country=excluded.country, currency=excluded.currency, budget_cap=excluded.budget_cap, "
                "platform_ratio=excluded.platform_ratio, agent_ratio=excluded.agent_ratio, merchant_ratio=excluded.merchant_ratio, "
                "min_order_amount=excluded.min_order_amount, allowed_categories=excluded.allowed_categories, "
                "effective_from=excluded.effective_from, effective_to=excluded.effective_to, recorded_at=excluded.recorded_at, "
                "updated_at=excluded.updated_at",
                (campaign_id, payload.get("country"), payload.get("currency"), fmt(budget_cap, decimals), fmt(used, decimals),
                 count, str(p), str(a), str(m), fmt(to_decimal(payload.get("min_order_amount"), ZERO), decimals),
                 _dumps(allowed), payload.get("effective_from") or _now_iso(), payload.get("effective_to"),
                 payload.get("recorded_at") or _now_iso(), _now_iso(), _now_iso()),
            )
        return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt(budget_cap, decimals)}

    # ------------------------------------------------------------------
    # #14 查询营销活动预算状态
    # ------------------------------------------------------------------
    def get_campaign(self, campaign_id: str, query: dict) -> tuple[int, dict]:
        with self.engine._read() as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            cap = to_decimal(row["budget_cap"], ZERO)
            used = to_decimal(row["budget_used"], ZERO)
            decimals = self.engine._decimals_for_currency(conn, row["currency"])
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": row["currency"],
                "budget_cap": fmt(cap, decimals),
                "budget_used": fmt(used, decimals),
                "budget_remaining": fmt(max(ZERO, cap - used), decimals),
                "orders_count": int(row["orders_count"]),
            }

    # ------------------------------------------------------------------
    # #15 发放绑定单次优惠券
    # ------------------------------------------------------------------
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = payload.get("coupon_id")
        campaign_id = payload.get("campaign_id")
        if not coupon_id or not campaign_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 coupon_id/campaign_id"}
        discount = to_decimal(payload.get("discount_amount"), ZERO)
        if discount < ZERO:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "discount_amount 非法"}
        with self.db.transaction() as conn:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if camp is None:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            decimals = self.engine._decimals_for_currency(conn, camp["currency"])
            conn.execute(
                "INSERT INTO coupons(coupon_id, campaign_id, discount_amount, user_id, status, expires_at, bound_at, used_at, order_id, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(coupon_id) DO UPDATE SET campaign_id=excluded.campaign_id, "
                "discount_amount=excluded.discount_amount, user_id=excluded.user_id, status=excluded.status, "
                "expires_at=excluded.expires_at, bound_at=excluded.bound_at, used_at=NULL, order_id=NULL",
                (coupon_id, campaign_id, fmt(discount, decimals), payload.get("user_id"), "ISSUED",
                 payload.get("expires_at"), payload.get("recorded_at") or _now_iso(), None, None, _now_iso()),
            )
        return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}

    # ------------------------------------------------------------------
    # #16 商家/门店专属协议覆盖
    # ------------------------------------------------------------------
    def override_contract(self, payload: dict) -> tuple[int, dict]:
        contract_id = payload.get("contract_id")
        target_id = payload.get("target_id")
        target_type = payload.get("target_type")
        if not contract_id or not target_id or target_type not in ("MERCHANT", "STORE"):
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "contract_id/target_id/target_type 非法"}
        tiers = payload.get("commission_tiers") or []
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO contracts(contract_id, target_id, target_type, commission_tiers, settlement_delay_days, effective_from, "
                "effective_to, recorded_at, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(contract_id) DO UPDATE SET "
                "target_id=excluded.target_id, target_type=excluded.target_type, commission_tiers=excluded.commission_tiers, "
                "settlement_delay_days=excluded.settlement_delay_days, effective_from=excluded.effective_from, "
                "effective_to=excluded.effective_to, recorded_at=excluded.recorded_at, updated_at=excluded.updated_at",
                (contract_id, target_id, target_type, _dumps(tiers), int(payload.get("settlement_delay_days", 0) or 0),
                 payload.get("effective_from") or _now_iso(), payload.get("effective_to"),
                 payload.get("recorded_at") or _now_iso(), _now_iso(), _now_iso()),
            )
        return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}

    # ------------------------------------------------------------------
    # #17 订单售后部分/全额退款
    # ------------------------------------------------------------------
    def _sum_refund_total(self, conn, order_id: str) -> Decimal:
        rows = conn.execute("SELECT total_refund_to_customer FROM refunds WHERE order_id=?", (order_id,)).fetchall()
        return sum((to_decimal(r["total_refund_to_customer"], ZERO) for r in rows), ZERO)

    def _refund_components(self, conn, order: dict, settlement) -> dict:
        """优先用结算时落库的 components；对第 1 轮老单回退到 splits + 订单字段推导。"""
        comp = _loads(settlement["components"], {}) or {}
        if comp:
            return comp
        splits = _loads(settlement["splits"], {}) or {}
        dp = _loads(order["delivery_pricing"], {}) or {}
        decimals = int(order["currency_decimals"])
        fx = to_decimal(order["fx_rate"], Decimal(1)) or Decimal(1)
        net_goods = to_decimal(settlement["net_goods"], ZERO)
        tax = to_decimal(settlement["tax_amount"], ZERO)
        tax_mode = order["tax_mode"]
        goods_gross = net_goods + tax if tax_mode == "INCLUSIVE" else net_goods
        delivery_fee = quantize(to_decimal(dp.get("customer_delivery_fee"), ZERO) * fx, decimals)
        rider_net = to_decimal(splits.get("rider_net"), ZERO)
        platform_net = to_decimal(splits.get("platform_net"), ZERO)
        agent_net = to_decimal(splits.get("agent_net"), ZERO)
        subsidy = max(ZERO, rider_net - delivery_fee)
        return {
            "net_goods": fmt(net_goods, decimals), "tax": fmt(tax, decimals),
            "goods_gross": fmt(goods_gross, decimals), "effective_gross": fmt(goods_gross, decimals),
            "customer_paid": splits.get("customer_paid"), "tax_mode": tax_mode,
            "platform_net": fmt(platform_net, decimals), "agent_net": fmt(agent_net, decimals),
            "platform_commission": fmt(platform_net + subsidy, decimals),
            "agent_commission": fmt(agent_net, decimals),
            "rider_net": fmt(rider_net, decimals), "delivery_fee": fmt(delivery_fee, decimals),
            "rider_subsidy": fmt(subsidy, decimals),
        }

    def _apply_refund(self, conn, order: dict, payload: dict, event_id=None) -> dict:
        reason = payload.get("reason")
        decimals = int(order["currency_decimals"])
        settlement = conn.execute("SELECT * FROM settlements WHERE order_id=?", (order["order_id"],)).fetchone()
        if settlement is None or settlement["entry_type"] != "SETTLEMENT":
            raise ValueError("订单无完单结算记录")
        comp = self._refund_components(conn, order, settlement)
        customer_paid = to_decimal(comp.get("customer_paid"), ZERO)
        net_goods = to_decimal(comp.get("net_goods"), ZERO)
        tax = to_decimal(comp.get("tax"), ZERO)
        goods_gross = to_decimal(comp.get("goods_gross"), ZERO)
        platform_commission = to_decimal(comp.get("platform_commission"), ZERO)
        agent_commission = to_decimal(comp.get("agent_commission"), ZERO)
        platform_net = to_decimal(comp.get("platform_net"), ZERO)
        agent_net = to_decimal(comp.get("agent_net"), ZERO)
        rider_net = to_decimal(comp.get("rider_net"), ZERO)
        delivery_fee = to_decimal(comp.get("delivery_fee"), ZERO)
        tax_mode = comp.get("tax_mode") or order["tax_mode"]

        prev_total = self._sum_refund_total(conn, order["order_id"])
        prev_net = to_decimal(order["refunded_net"], ZERO)
        prev_delivery = to_decimal(order["refunded_delivery"], ZERO)

        line_refunds = payload.get("line_refunds") or []
        if line_refunds:
            items_refund = sum((to_decimal(x.get("refund_amount"), ZERO) for x in line_refunds), ZERO)
        else:
            items_refund = to_decimal(payload.get("refund_items_amount"), ZERO)
        items_refund = quantize(items_refund, decimals)
        if payload.get("refund_tax_amount") is None:
            tax_refund = quantize(items_refund * tax / goods_gross, decimals) if goods_gross > 0 else ZERO
        else:
            tax_refund = quantize(to_decimal(payload.get("refund_tax_amount"), ZERO), decimals)
        delivery_refund = quantize(to_decimal(payload.get("refund_delivery_amount"), ZERO), decimals)
        if payload.get("total_refund_to_customer") is None:
            total = items_refund + tax_refund + delivery_refund
        else:
            total = to_decimal(payload.get("total_refund_to_customer"), ZERO)
        total = quantize(total, decimals)
        if total <= 0:
            return {"ok": False, "error": "BAD_REQUEST", "detail": "退款金额必须为正"}
        if prev_total + total > customer_paid + Decimal("0.005"):
            return {"ok": False, "error": "REFUND_EXCEEDS_PAID"}
        net_items = items_refund - tax_refund if tax_mode == "INCLUSIVE" else items_refund
        new_net = prev_net + net_items
        new_delivery = prev_delivery + delivery_refund
        if net_goods > 0 and new_net > net_goods + Decimal("0.005"):
            return {"ok": False, "error": "REFUND_EXCEEDS_GOODS"}
        if delivery_fee > 0 and new_delivery > delivery_fee + Decimal("0.005"):
            return {"ok": False, "error": "REFUND_EXCEEDS_DELIVERY"}

        goods_ratio = (new_net / net_goods) if net_goods > 0 else ZERO
        delivery_ratio = (new_delivery / delivery_fee) if delivery_fee > 0 else ZERO

        rev_platform = ZERO
        rev_agent = ZERO
        if reason == "GOODWILL":
            platform_delta = -total
            agent_delta = ZERO
            rider_delta = ZERO
            tax_delta = ZERO
            merchant_delta = ZERO
        else:
            if reason == "ORDER_ABORTED":
                platform_delta = -quantize(platform_net * goods_ratio, decimals)
                agent_delta = -quantize(agent_net * goods_ratio, decimals)
                rider_delta = -quantize(rider_net * delivery_ratio, decimals)
                rev_platform = -platform_delta
                rev_agent = -agent_delta
            else:  # 商家责任：骑手不担责
                platform_delta = -quantize(platform_commission * goods_ratio, decimals)
                agent_delta = -quantize(agent_commission * goods_ratio, decimals)
                rider_delta = ZERO
                rev_platform = -platform_delta
                rev_agent = -agent_delta
            tax_delta = -quantize(tax * goods_ratio, decimals)
            merchant_delta = quantize(-total - (platform_delta + agent_delta + rider_delta + tax_delta), decimals)

        conn.execute(
            "UPDATE orders SET refunded_net=?, refunded_delivery=?, refunded_commission_platform=?, "
            "refunded_commission_agent=?, updated_at=? WHERE order_id=?",
            (fmt(new_net, decimals), fmt(new_delivery, decimals),
             fmt(to_decimal(order["refunded_commission_platform"], ZERO) + rev_platform, decimals),
             fmt(to_decimal(order["refunded_commission_agent"], ZERO) + rev_agent, decimals),
             _now_iso(), order["order_id"]),
        )
        refunded_at = payload.get("refunded_at") or _now_iso()
        recorded_at = payload.get("recorded_at") or _now_iso()
        resp_merchant, resp_agent = self.engine._responsible_merchant(conn, order, refunded_at)
        splits = {
            "customer_cash_delta": fmt(-total, decimals),
            "merchant_delta": fmt(merchant_delta, decimals),
            "platform_delta": fmt(platform_delta, decimals),
            "agent_delta": fmt(agent_delta, decimals),
            "rider_delta": fmt(rider_delta, decimals),
            "tax_delta": fmt(tax_delta, decimals),
        }
        conn.execute(
            "INSERT OR REPLACE INTO refunds(refund_id, order_id, event_id, reason, line_refunds, refund_items_amount, "
            "refund_tax_amount, refund_delivery_amount, total_refund_to_customer, fx_rate, refunded_at, recorded_at, status, "
            "splits, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (payload.get("refund_id"), order["order_id"], event_id, reason, _dumps(line_refunds),
             fmt(items_refund, decimals), fmt(tax_refund, decimals), fmt(delivery_refund, decimals), fmt(total, decimals),
             None if payload.get("fx_rate") is None else str(payload.get("fx_rate")), refunded_at, recorded_at, "APPLIED",
             _dumps(splits), _now_iso()),
        )
        self.engine._insert_ledger(
            conn, entry_type="REFUND", order_id=order["order_id"], period=refunded_at[:7], currency=order["settlement_currency"],
            country=order["country"], merchant_id=resp_merchant, agent_id=resp_agent, rider_id=order["rider_id"],
            merchant_delta=fmt(merchant_delta, decimals), platform_delta=fmt(platform_delta, decimals),
            agent_delta=fmt(agent_delta, decimals), rider_delta=fmt(rider_delta, decimals),
            tax_delta=fmt(tax_delta, decimals), customer_cash_delta=fmt(-total, decimals),
            occurred_at=refunded_at, recorded_at=recorded_at, explanation=f"Refund {reason}",
            funds_stage=settlement["funds_stage"], released_at=settlement["released_at"],
        )
        return {
            "ok": True,
            "refund_id": payload.get("refund_id"),
            "order_id": order["order_id"],
            "duplicate": False,
            "status": "APPLIED",
            "splits": splits,
        }

    def refund_order(self, order_id: str, payload: dict) -> tuple[int, dict]:
        reason = payload.get("reason")
        if reason not in REFUND_REASONS:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "reason 非法"}
        refund_id = payload.get("refund_id")
        event_id = payload.get("event_id")
        with self.db.transaction() as conn:
            if event_id:
                dup = self.engine._duplicate_result(conn, event_id)
                if dup is not None:
                    return 200, dup
            if refund_id:
                row = conn.execute("SELECT * FROM refunds WHERE refund_id=?", (refund_id,)).fetchone()
                if row is not None:
                    return 200, {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": True,
                                 "status": row["status"], "splits": _loads(row["splits"], {})}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None or order["status"] != "COMPLETED":
                result = {"ok": True, "refund_id": refund_id, "order_id": order_id, "duplicate": False, "status": "PENDING_ORDER"}
                self.engine._stash_event(conn, event_id, order_id, "REFUND", payload, result)
                return 202, result
            result = self._apply_refund(conn, order, payload, event_id=event_id)
            if not result.get("ok"):
                return 409 if result.get("error", "").startswith("REFUND_EXCEEDS") else 400, result
            self.engine._record_event(conn, event_id, order_id, "REFUND", payload, "APPLIED", result)
        return 200, result

    def drain_pending_refunds(self, conn, order_id: str) -> None:
        rows = conn.execute("SELECT * FROM pending_events WHERE order_id=? AND event_type='REFUND' ORDER BY id", (order_id,)).fetchall()
        for row in rows:
            payload = _loads(row["payload"], {}) or {}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            result = {"ok": False, "error": "ORDER_NOT_COMPLETED"}
            if order is not None and order["status"] == "COMPLETED":
                result = self._apply_refund(conn, order, payload, event_id=row["event_id"])
                self.engine._record_event(conn, row["event_id"], order_id, "REFUND", payload, "APPLIED", result)
            conn.execute("DELETE FROM pending_events WHERE id=?", (row["id"],))

    # ------------------------------------------------------------------
    # #18 查询订单历史退款列表
    # ------------------------------------------------------------------
    def list_refunds(self, order_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        with self.engine._read() as conn:
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                return 404, {"ok": False, "error": "NOT_FOUND"}
            if not self.engine._is_allowed(conn, actor, order["store_id"]):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            rows = conn.execute("SELECT * FROM refunds WHERE order_id=? ORDER BY created_at", (order_id,)).fetchall()
            refunds = [{"refund_id": r["refund_id"], "reason": r["reason"],
                        "total_refund_to_customer": r["total_refund_to_customer"], "status": r["status"],
                        "refunded_at": r["refunded_at"]} for r in rows]
            total = sum((to_decimal(r["total_refund_to_customer"], ZERO) for r in rows), ZERO)
            decimals = int(order["currency_decimals"])
        return 200, {"ok": True, "order_id": order_id, "refund_count": len(rows),
                     "refunded_total": fmt(total, decimals), "refunds": refunds}

    # ------------------------------------------------------------------
    # #19 已完单追加骑手补贴
    # ------------------------------------------------------------------
    def adjust_delivery(self, order_id: str, payload: dict) -> tuple[int, dict]:
        adjustment_id = payload.get("adjustment_id")
        if not adjustment_id:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "缺少 adjustment_id"}
        extra = to_decimal(payload.get("extra_rider_payout"), ZERO)
        if extra <= 0:
            return 400, {"ok": False, "error": "BAD_AMOUNT", "detail": "extra_rider_payout 必须为正"}
        p = to_decimal(payload.get("platform_share_ratio"), ZERO)
        a = to_decimal(payload.get("agent_share_ratio"), ZERO)
        if abs((p + a) - Decimal(1)) > Decimal("0.0001"):
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "平台与代理分摊比例合计必须为 1"}
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM delivery_adjustments WHERE adjustment_id=?", (adjustment_id,)).fetchone()
            if row is not None:
                return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": row["order_id"], "duplicate": True}
            order = conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()
            if order is None:
                return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
            if order["status"] != "COMPLETED":
                return 409, {"ok": False, "error": "ORDER_NOT_COMPLETED"}
            decimals = int(order["currency_decimals"])
            p_amt = quantize(extra * p, decimals)
            a_amt = quantize(extra - p_amt, decimals)
            occurred_at = payload.get("occurred_at") or _now_iso()
            recorded_at = payload.get("recorded_at") or _now_iso()
            conn.execute(
                "INSERT INTO delivery_adjustments(adjustment_id, order_id, extra_rider_payout, platform_share_ratio, "
                "agent_share_ratio, reason, occurred_at, recorded_at, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (adjustment_id, order_id, fmt(extra, decimals), str(p), str(a), payload.get("reason"), occurred_at, recorded_at, _now_iso()),
            )
            self.engine._insert_ledger(
                conn, entry_type="DELIVERY_ADJUSTMENT", order_id=order_id, period=occurred_at[:7],
                currency=order["settlement_currency"], country=order["country"], merchant_id=order["merchant_id"],
                agent_id=order["agent_id"], rider_id=order["rider_id"], merchant_delta=fmt(ZERO, decimals),
                platform_delta=fmt(-p_amt, decimals), agent_delta=fmt(-a_amt, decimals), rider_delta=fmt(extra, decimals),
                tax_delta=fmt(ZERO, decimals), customer_cash_delta=fmt(ZERO, decimals), occurred_at=occurred_at,
                recorded_at=recorded_at, explanation=f"Delivery adjustment: {payload.get('reason') or ''}",
                funds_stage="PENDING",
            )
        return 200, {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}

    # ------------------------------------------------------------------
    # #20 立案发起投诉争议冻结
    # ------------------------------------------------------------------
    def open_dispute(self, payload: dict) -> tuple[int, dict]:
        dispute_id = payload.get("dispute_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        freeze_amount = to_decimal(payload.get("freeze_amount"), ZERO)
        if not dispute_id or not merchant_id or not currency or freeze_amount <= 0:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "dispute_id/merchant_id/currency/freeze_amount 非法"}
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is not None:
                return 200, {"ok": True, "dispute_id": dispute_id, "status": row["status"],
                             "frozen_amount": row["freeze_amount"], "duplicate": True}
            decimals = self.engine._decimals_for_currency(conn, currency)
            opened_at = payload.get("opened_at") or _now_iso()
            recorded_at = payload.get("recorded_at") or _now_iso()
            conn.execute(
                "INSERT INTO disputes(dispute_id, order_id, merchant_id, currency, freeze_amount, frozen_remaining, reason, status, "
                "verdict, penalty_total, merchant_penalty_ratio, opened_at, resolved_at, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (dispute_id, payload.get("order_id"), merchant_id, currency, fmt(freeze_amount, decimals),
                 fmt(freeze_amount, decimals), payload.get("reason"), "OPEN", None, None, None, opened_at, None,
                 recorded_at, _now_iso()),
            )
            conn.execute(
                "INSERT INTO account_frozen(entity_id, currency, frozen_balance, withdrawn_total, pending_withdrawal) VALUES(?,?,?,'0','0') "
                "ON CONFLICT(entity_id, currency) DO UPDATE SET frozen_balance=frozen_balance+excluded.frozen_balance",
                (merchant_id, currency, fmt(freeze_amount, decimals)),
            )
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "OPEN", "frozen_amount": fmt(freeze_amount, decimals)}

    # ------------------------------------------------------------------
    # #21 仲裁结案与责任扣罚
    # ------------------------------------------------------------------
    def resolve_dispute(self, dispute_id: str, payload: dict) -> tuple[int, dict]:
        verdict = payload.get("verdict")
        if verdict not in VERDICTS:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "verdict 非法"}
        event_id = payload.get("event_id")
        with self.db.transaction() as conn:
            if event_id:
                dup = self.engine._duplicate_result(conn, event_id)
                if dup is not None:
                    return 200, dup
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if row["status"] == "RESOLVED":
                return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": row["verdict"], "duplicate": True}
            decimals = self.engine._decimals_for_currency(conn, row["currency"])
            penalty = to_decimal(payload.get("penalty_total"), ZERO) if verdict != "DISMISS" else ZERO
            ratio = to_decimal(payload.get("merchant_penalty_ratio"), Decimal(1))
            if ratio < 0 or ratio > 1:
                return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "merchant_penalty_ratio 非法"}
            merchant_delta = ZERO
            agent_delta = ZERO
            platform_delta = ZERO
            if verdict == "MERCHANT_PENALTY":
                merchant_delta = -penalty
                platform_delta = penalty
            elif verdict == "SPLIT_LIABILITY":
                merchant_delta = -quantize(penalty * ratio, decimals)
                agent_delta = -quantize(penalty - merchant_delta, decimals)
                platform_delta = penalty
            occurred_at = payload.get("occurred_at") or _now_iso()
            recorded_at = payload.get("recorded_at") or _now_iso()
            conn.execute(
                "UPDATE disputes SET status='RESOLVED', verdict=?, penalty_total=?, merchant_penalty_ratio=?, "
                "frozen_remaining='0', resolved_at=?, recorded_at=? WHERE dispute_id=?",
                (verdict, fmt(penalty, decimals), str(ratio), occurred_at, recorded_at, dispute_id),
            )
            conn.execute(
                "INSERT INTO account_frozen(entity_id, currency, frozen_balance, withdrawn_total, pending_withdrawal) VALUES(?,?,?,'0','0') "
                "ON CONFLICT(entity_id, currency) DO UPDATE SET frozen_balance=MAX(0, frozen_balance-excluded.frozen_balance)",
                (row["merchant_id"], row["currency"], fmt(to_decimal(row["frozen_remaining"], ZERO), decimals)),
            )
            self.engine._insert_ledger(
                conn, entry_type="DISPUTE_PENALTY", order_id=row["order_id"], period=occurred_at[:7], currency=row["currency"],
                country=self.engine._entity_country(conn, row["merchant_id"]), merchant_id=row["merchant_id"], agent_id=None, rider_id=None,
                merchant_delta=fmt(merchant_delta, decimals), platform_delta=fmt(platform_delta, decimals),
                agent_delta=fmt(agent_delta, decimals), rider_delta=fmt(ZERO, decimals), tax_delta=fmt(ZERO, decimals),
                customer_cash_delta=fmt(ZERO, decimals), occurred_at=occurred_at, recorded_at=recorded_at,
                explanation=f"Dispute {dispute_id} resolved: {verdict}", funds_stage="SETTLED",
            )
            result = {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}
            self.engine._record_event(conn, event_id, dispute_id, "DISPUTE_RESOLVE", payload, "RESOLVED", result)
        return 200, result

    # ------------------------------------------------------------------
    # #22 查询争议详情
    # ------------------------------------------------------------------
    def get_dispute(self, dispute_id: str, query: dict) -> tuple[int, dict]:
        actor = get_actor_id()
        with self.engine._read() as conn:
            row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
            if not self.engine._is_allowed(conn, actor, row["merchant_id"]):
                return 403, {"ok": False, "error": "FORBIDDEN"}
            decimals = self.engine._decimals_for_currency(conn, row["currency"])
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "order_id": row["order_id"],
                "merchant_id": row["merchant_id"],
                "currency": row["currency"],
                "status": row["status"],
                "verdict": row["verdict"],
                "frozen_amount": fmt(ZERO if row["status"] == "RESOLVED" else to_decimal(row["frozen_remaining"], ZERO), decimals),
                "penalty_total": fmt(to_decimal(row["penalty_total"], ZERO), decimals),
            }

    # ------------------------------------------------------------------
    # #23 扣收商家增值服务费
    # ------------------------------------------------------------------
    def charge_value_added(self, payload: dict) -> tuple[int, dict]:
        charge_id = payload.get("charge_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        if not charge_id or not merchant_id or not currency:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "charge_id/merchant_id/currency 非法"}
        ex_tax = to_decimal(payload.get("amount_ex_tax"), ZERO)
        if ex_tax <= 0:
            return 400, {"ok": False, "error": "BAD_AMOUNT", "detail": "amount_ex_tax 必须为正"}
        rate = to_decimal(payload.get("tax_rate"), ZERO)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM value_added_charges WHERE charge_id=?", (charge_id,)).fetchone()
            if row is not None:
                return 200, {"ok": True, "charge_id": charge_id, "total_charged": row["total_charged"],
                             "debt_incurred": row["debt_incurred"], "duplicate": True}
            decimals = self.engine._decimals_for_currency(conn, currency)
            tax = quantize(ex_tax * rate, decimals)
            total = quantize(ex_tax + tax, decimals)
            before_net = self._merchant_net(conn, merchant_id, currency)
            occurred_at = payload.get("occurred_at") or _now_iso()
            recorded_at = payload.get("recorded_at") or _now_iso()
            conn.execute(
                "INSERT INTO value_added_charges(charge_id, merchant_id, country, currency, service_type, amount_ex_tax, tax_rate, "
                "tax_amount, total_charged, debt_incurred, occurred_at, recorded_at, period_month, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (charge_id, merchant_id, payload.get("country"), currency, payload.get("service_type"), fmt(ex_tax, decimals),
                 str(rate), fmt(tax, decimals), fmt(total, decimals), "0", occurred_at, recorded_at, occurred_at[:7], _now_iso()),
            )
            self.engine._insert_ledger(
                conn, entry_type="VALUE_ADDED", order_id=None, period=occurred_at[:7], currency=currency, country=payload.get("country"),
                merchant_id=merchant_id, agent_id=None, rider_id=None, merchant_delta=fmt(-total, decimals),
                platform_delta=fmt(ex_tax, decimals), agent_delta=fmt(ZERO, decimals), rider_delta=fmt(ZERO, decimals),
                tax_delta=fmt(tax, decimals), customer_cash_delta=fmt(ZERO, decimals), occurred_at=occurred_at,
                recorded_at=recorded_at, explanation=f"Value-added charge {payload.get('service_type')}",
                funds_stage="SETTLED",
            )
            after_net = self._merchant_net(conn, merchant_id, currency)
            debt_incurred = max(ZERO, -after_net) - max(ZERO, -before_net)
            conn.execute("UPDATE value_added_charges SET debt_incurred=? WHERE charge_id=?",
                         (fmt(debt_incurred, decimals), charge_id))
        return 200, {"ok": True, "charge_id": charge_id, "total_charged": fmt(total, decimals),
                     "debt_incurred": fmt(debt_incurred, decimals)}

    # ------------------------------------------------------------------
    # #24 穿仓欠款主动追偿冲抵
    # ------------------------------------------------------------------
    def clawback_debt(self, payload: dict) -> tuple[int, dict]:
        clawback_id = payload.get("clawback_id")
        merchant_id = payload.get("merchant_id")
        currency = payload.get("currency")
        if not clawback_id or not merchant_id or not currency:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "clawback_id/merchant_id/currency 非法"}
        recorded_at = payload.get("recorded_at") or _now_iso()
        target = parse_ts(recorded_at)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM clawbacks WHERE clawback_id=?", (clawback_id,)).fetchone()
            if row is not None:
                return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                             "recovered_amount": row["recovered_amount"], "remaining_debt": row["remaining_debt"],
                             "duplicate": True}
            decimals = self.engine._decimals_for_currency(conn, currency)
            pending_before, settled_before = self._merchant_balance_parts(conn, merchant_id, currency)
            debt_before = max(ZERO, -pending_before) + max(ZERO, -settled_before)
            rows = conn.execute("SELECT * FROM settlements WHERE funds_stage='PENDING'").fetchall()
            for srow in rows:
                if srow["merchant_id"] != merchant_id or srow["currency"] != currency:
                    continue
                occurrence = parse_ts(srow["occurrence_at"])
                if occurrence is None:
                    continue
                if occurrence + timedelta(days=int(srow["delay_days"] or 0)) <= target:
                    conn.execute(
                        "UPDATE settlements SET funds_stage='SETTLED', released_at=?, release_id=? WHERE order_id=?",
                        (recorded_at, clawback_id, srow["order_id"]),
                    )
                    conn.execute(
                        "UPDATE ledger_entries SET funds_stage='SETTLED', released_at=?, release_id=? WHERE order_id=? AND funds_stage='PENDING'",
                        (recorded_at, clawback_id, srow["order_id"]),
                    )
            pending_after, settled_after = self._merchant_balance_parts(conn, merchant_id, currency)
            debt_after = max(ZERO, -pending_after) + max(ZERO, -settled_after)
            recovered = debt_before - debt_after
            conn.execute(
                "INSERT INTO clawbacks(clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (clawback_id, merchant_id, currency, fmt(recovered, decimals), fmt(debt_after, decimals), recorded_at, _now_iso()),
            )
        return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                     "recovered_amount": fmt(recovered, decimals), "remaining_debt": fmt(debt_after, decimals)}

    # ------------------------------------------------------------------
    # #25 月度超额累进阶梯清算回补
    # ------------------------------------------------------------------
    def settle_brackets(self, payload: dict) -> tuple[int, dict]:
        settlement_id = payload.get("settlement_id")
        country = payload.get("country")
        period = payload.get("period")
        if not settlement_id or not country or not period:
            return 400, {"ok": False, "error": "BAD_REQUEST", "detail": "settlement_id/country/period 非法"}
        recorded_at = payload.get("recorded_at") or _now_iso()
        with self.db.transaction() as conn:
            existing = conn.execute("SELECT * FROM period_settlements WHERE settlement_id=?", (settlement_id,)).fetchone()
            if existing is not None:
                adj_rows = conn.execute("SELECT * FROM period_adjustments WHERE settlement_id=?", (settlement_id,)).fetchall()
                return 200, {
                    "ok": True, "settlement_id": settlement_id, "period": existing["period"],
                    "adjusted_merchants_count": int(existing["adjusted_merchants_count"]),
                    "adjustments": [{
                        "merchant_id": r["merchant_id"], "currency": r["currency"],
                        "delta_merchant_net": r["delta_merchant_net"], "delta_platform_net": r["delta_platform_net"],
                        "delta_agent_net": r["delta_agent_net"],
                    } for r in adj_rows],
                }
            orders = conn.execute(
                "SELECT * FROM orders WHERE country=? AND period_month=? AND status='COMPLETED'", (country, period)
            ).fetchall()
            by_merchant: dict[str, list] = {}
            for order in orders:
                by_merchant.setdefault(order["merchant_id"], []).append(order)
            adjustments = []
            for merchant_id, merchant_orders in by_merchant.items():
                currency = merchant_orders[0]["settlement_currency"]
                decimals = int(merchant_orders[0]["currency_decimals"])
                total_effective = ZERO
                actual_platform = ZERO
                actual_agent = ZERO
                latest_terms = None
                latest_order = None
                for order in merchant_orders:
                    net = to_decimal(order["net_goods"], ZERO)
                    refunded = to_decimal(order["refunded_net"], ZERO)
                    total_effective += max(ZERO, net - refunded)
                    actual_platform += to_decimal(order["commission_platform"], ZERO) - to_decimal(order["refunded_commission_platform"], ZERO)
                    actual_agent += to_decimal(order["commission_agent"], ZERO) - to_decimal(order["refunded_commission_agent"], ZERO)
                    if latest_order is None or (order["ordered_at"] or "") > (latest_order["ordered_at"] or ""):
                        latest_order = order
                        latest_terms = _loads(order["terms"], {}) or {}
                tiers = (latest_terms or {}).get("tiers") or []
                correct_platform, correct_agent = billing.progressive_commission(tiers, total_effective)
                correct_platform = quantize(correct_platform, decimals)
                correct_agent = quantize(correct_agent, decimals)
                delta_platform = quantize(correct_platform - actual_platform, decimals)
                delta_agent = quantize(correct_agent - actual_agent, decimals)
                delta_merchant = quantize(-(delta_platform + delta_agent), decimals)
                if delta_platform == 0 and delta_agent == 0 and delta_merchant == 0:
                    continue
                conn.execute(
                    "INSERT INTO period_adjustments(settlement_id, merchant_id, currency, delta_merchant_net, delta_platform_net, "
                    "delta_agent_net, created_at) VALUES(?,?,?,?,?,?,?)",
                    (settlement_id, merchant_id, currency, fmt(delta_merchant, decimals), fmt(delta_platform, decimals),
                     fmt(delta_agent, decimals), _now_iso()),
                )
                self.engine._insert_ledger(
                    conn, entry_type="ADJUSTMENT", order_id=None, period=period, currency=currency, country=country,
                    merchant_id=merchant_id, agent_id=None, rider_id=None, merchant_delta=fmt(delta_merchant, decimals),
                    platform_delta=fmt(delta_platform, decimals), agent_delta=fmt(delta_agent, decimals),
                    rider_delta=fmt(ZERO, decimals), tax_delta=fmt(ZERO, decimals), customer_cash_delta=fmt(ZERO, decimals),
                    occurred_at=recorded_at, recorded_at=recorded_at, explanation=f"Monthly bracket settlement {settlement_id}",
                    funds_stage="SETTLED",
                )
                adjustments.append({
                    "merchant_id": merchant_id, "currency": currency,
                    "delta_merchant_net": fmt(delta_merchant, decimals),
                    "delta_platform_net": fmt(delta_platform, decimals),
                    "delta_agent_net": fmt(delta_agent, decimals),
                })
            conn.execute(
                "INSERT INTO period_settlements(settlement_id, country, period, settled_at, recorded_at, adjusted_merchants_count, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (settlement_id, country, period, payload.get("settled_at") or recorded_at, recorded_at, len(adjustments), _now_iso()),
            )
        return 200, {"ok": True, "settlement_id": settlement_id, "period": period,
                     "adjusted_merchants_count": len(adjustments), "adjustments": adjustments}
