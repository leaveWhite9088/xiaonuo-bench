# -*- coding: utf-8 -*-
"""三方联合营销活动预算池、单次核销券管理与多税率行分摊。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import sqlite3

from money import (
    ONE,
    ZERO,
    ValidationError,
    allocate_proportional,
    fmt_amount,
    quantize_amount,
    to_decimal,
    to_non_negative_decimal,
)
from rules import RuleService
from time_utils import now_utc_iso, to_utc_key


class CampaignConflictError(Exception):
    """活动预算不足、优惠券已核销或过期等 409 冲突。"""


@dataclass
class LineCouponAllocation:
    line_index: int
    merchant_discount: Decimal
    platform_subsidy: Decimal
    agent_subsidy: Decimal


class CampaignService:
    def __init__(self, rules: RuleService) -> None:
        self.rules = rules

    def upsert_campaign(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        campaign_id = str(payload.get("campaign_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        currency = str(payload.get("currency") or "").strip().upper()
        if not campaign_id or not country or not currency:
            return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}

        try:
            budget_cap = to_non_negative_decimal(payload.get("budget_cap"), "budget_cap")
            p_ratio = to_non_negative_decimal(payload.get("platform_ratio", "0"), "platform_ratio")
            a_ratio = to_non_negative_decimal(payload.get("agent_ratio", "0"), "agent_ratio")
            m_ratio = to_non_negative_decimal(payload.get("merchant_ratio", "0"), "merchant_ratio")
            min_amt = to_non_negative_decimal(payload.get("min_order_amount", "0"), "min_order_amount")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}

        if p_ratio + a_ratio + m_ratio != ONE:
            return 400, {"ok": False, "error": "INVALID_RATIO_SUM"}

        effective_from = str(payload.get("effective_from") or now_utc_iso()).strip()
        effective_to = payload.get("effective_to")
        if effective_to is not None:
            effective_to = str(effective_to).strip() or None
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        try:
            eff_from_utc = to_utc_key(effective_from)
            eff_to_utc = to_utc_key(effective_to) if effective_to else None
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        decimals = self.rules.get_currency_decimals(conn, currency)
        allowed_cats = payload.get("allowed_categories") or []

        conn.execute(
            """
            INSERT INTO campaigns(
                campaign_id, country, currency, budget_cap,
                platform_ratio, agent_ratio, merchant_ratio,
                min_order_amount, allowed_categories_json,
                effective_from, effective_from_utc, effective_to, effective_to_utc,
                recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(campaign_id) DO UPDATE SET
                country = excluded.country,
                currency = excluded.currency,
                budget_cap = excluded.budget_cap,
                platform_ratio = excluded.platform_ratio,
                agent_ratio = excluded.agent_ratio,
                merchant_ratio = excluded.merchant_ratio,
                min_order_amount = excluded.min_order_amount,
                allowed_categories_json = excluded.allowed_categories_json,
                effective_from = excluded.effective_from,
                effective_from_utc = excluded.effective_from_utc,
                effective_to = excluded.effective_to,
                effective_to_utc = excluded.effective_to_utc
            """,
            (
                campaign_id,
                country,
                currency,
                fmt_amount(budget_cap, decimals),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                fmt_amount(min_amt, decimals),
                json.dumps(allowed_cats, ensure_ascii=False),
                effective_from,
                eff_from_utc,
                effective_to,
                eff_to_utc,
                recorded_at,
                rec_utc,
            ),
        )
        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "budget_cap": fmt_amount(budget_cap, decimals),
        }

    def get_campaign(
        self, conn: sqlite3.Connection, campaign_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        as_of = query.get("as_of")
        as_of_utc: str | None = None
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        camp = conn.execute(
            "SELECT * FROM campaigns WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()
        if not camp or (as_of_utc and camp["recorded_at_utc"] > as_of_utc):
            return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

        clauses = ["campaign_id = ?", "status = 'USED'"]
        params: list[str] = [campaign_id]
        if as_of_utc:
            clauses.append("recorded_at_utc <= ?")
            params.append(as_of_utc)

        usages = conn.execute(
            f"""
            SELECT subsidy_amount, order_id
            FROM campaign_usages
            WHERE {' AND '.join(clauses)}
            """,
            params,
        ).fetchall()

        decimals = self.rules.get_currency_decimals(conn, camp["currency"])
        budget_cap = Decimal(camp["budget_cap"])
        budget_used = sum((Decimal(u["subsidy_amount"]) for u in usages), ZERO)
        orders_count = len({u["order_id"] for u in usages})
        budget_remaining = max(ZERO, budget_cap - budget_used)

        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "currency": camp["currency"],
            "budget_cap": fmt_amount(budget_cap, decimals),
            "budget_used": fmt_amount(budget_used, decimals),
            "budget_remaining": fmt_amount(budget_remaining, decimals),
            "orders_count": orders_count,
        }

    def bind_coupon(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        coupon_id = str(payload.get("coupon_id") or "").strip()
        campaign_id = str(payload.get("campaign_id") or "").strip()
        user_id = payload.get("user_id")
        if user_id is not None:
            user_id = str(user_id).strip() or None
        expires_at = str(payload.get("expires_at") or "2099-12-31T23:59:59Z").strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not coupon_id or not campaign_id:
            return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}

        camp = conn.execute("SELECT currency FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if not camp:
            return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

        try:
            discount = to_non_negative_decimal(payload.get("discount_amount"), "discount_amount")
            exp_utc = to_utc_key(expires_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_COUPON_FIELD", "detail": str(exc)}

        existing = conn.execute("SELECT coupon_id, campaign_id, status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "coupon_id": existing["coupon_id"],
                "campaign_id": existing["campaign_id"],
                "status": existing["status"],
            }

        decimals = self.rules.get_currency_decimals(conn, camp["currency"])
        conn.execute(
            """
            INSERT INTO coupons(
                coupon_id, campaign_id, discount_amount, user_id,
                expires_at, expires_at_utc, status, used_by_order_id,
                recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, 'ISSUED', NULL, ?, ?)
            """,
            (
                coupon_id,
                campaign_id,
                fmt_amount(discount, decimals),
                user_id,
                expires_at,
                exp_utc,
                recorded_at,
                rec_utc,
            ),
        )
        return 200, {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": campaign_id,
            "status": "ISSUED",
        }

    def consume_order_coupons(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        lines: list[dict],
        fx: Decimal,
        decimals: int,
        ordered_at_utc: str,
        recorded_at: str,
        recorded_at_utc: str,
        coupons_payload: list[dict],
    ) -> list[LineCouponAllocation]:
        """校验并核销订单优惠券，扣减活动预算并返回逐行分摊结果。"""
        n = len(lines)
        allocs = [LineCouponAllocation(i, ZERO, ZERO, ZERO) for i in range(n)]
        if not coupons_payload:
            return allocs

        line_grosses = [
            quantize_amount(Decimal(str(ln["unit_price"])) * Decimal(int(ln["qty"])) * fx, decimals)
            for ln in lines
        ]
        total_goods_gross = sum(line_grosses, ZERO)

        for c in coupons_payload:
            if not isinstance(c, dict):
                raise ValidationError("优惠券元素必须为对象")

            coupon_id = str(c.get("coupon_id") or "").strip() or None
            campaign_id = str(c.get("campaign_id") or "").strip() or None
            bound = None
            if coupon_id:
                bound = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()

            if bound:
                if bound["status"] != "ISSUED":
                    raise CampaignConflictError(f"优惠券 {coupon_id} 已使用或不可用 ({bound['status']})")
                if ordered_at_utc > bound["expires_at_utc"]:
                    raise CampaignConflictError(f"优惠券 {coupon_id} 已过期")
                campaign_id = bound["campaign_id"]
                discount_raw = c.get("discount_amount")
                discount = (
                    to_non_negative_decimal(discount_raw, "discount_amount")
                    if discount_raw is not None
                    else Decimal(bound["discount_amount"])
                )
            else:
                discount = to_non_negative_decimal(c.get("discount_amount", "0"), "discount_amount")

            camp = None
            if campaign_id:
                camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
                if not camp:
                    if bound:
                        raise CampaignConflictError(f"营销活动 {campaign_id} 不存在")
                else:
                    if ordered_at_utc < camp["effective_from_utc"] or (
                        camp["effective_to_utc"] and ordered_at_utc > camp["effective_to_utc"]
                    ):
                        raise CampaignConflictError(f"营销活动 {campaign_id} 未在有效期内")
                    if total_goods_gross < Decimal(camp["min_order_amount"]):
                        raise CampaignConflictError(f"未达到活动 {campaign_id} 最低消费门槛")

            if camp:
                p_ratio = Decimal(str(c.get("platform_ratio", camp["platform_ratio"])))
                a_ratio = Decimal(str(c.get("agent_ratio", camp["agent_ratio"])))
                m_ratio = Decimal(str(c.get("merchant_ratio", camp["merchant_ratio"])))
                allowed_cats = (
                    c["allowed_categories"]
                    if c.get("allowed_categories") is not None
                    else json.loads(camp["allowed_categories_json"])
                )
            else:
                p_ratio = to_non_negative_decimal(c.get("platform_ratio", "0"), "platform_ratio")
                a_ratio = to_non_negative_decimal(c.get("agent_ratio", "0"), "agent_ratio")
                m_ratio_raw = c.get("merchant_ratio")
                if m_ratio_raw is None:
                    m_ratio = max(ZERO, ONE - p_ratio - a_ratio)
                else:
                    m_ratio = to_non_negative_decimal(m_ratio_raw, "merchant_ratio")
                allowed_cats = c.get("allowed_categories") or []

            if p_ratio + a_ratio + m_ratio != ONE:
                raise ValidationError("优惠券出资比例之和必须等于 1")

            discount_q = quantize_amount(discount * fx if not bound else discount, decimals)
            if discount_q <= ZERO:
                continue

            # 校验并扣减活动预算（仅平台+代理出资消耗活动预算）
            p_total, a_total, m_total = allocate_proportional(
                discount_q, [p_ratio, a_ratio, m_ratio], decimals
            )
            subsidy_consumed = quantize_amount(p_total + a_total, decimals)

            if camp:
                used_row = conn.execute(
                    "SELECT COALESCE(SUM(CAST(subsidy_amount AS NUMERIC)), 0) AS used FROM campaign_usages WHERE campaign_id = ? AND status = 'USED'",
                    (camp["campaign_id"],),
                ).fetchone()
                # 使用 Python Decimal 精确累加避免 SQLite NUMERIC 浮点误差
                usage_rows = conn.execute(
                    "SELECT subsidy_amount FROM campaign_usages WHERE campaign_id = ? AND status = 'USED'",
                    (camp["campaign_id"],),
                ).fetchall()
                budget_used = sum((Decimal(r["subsidy_amount"]) for r in usage_rows), ZERO)
                budget_cap = Decimal(camp["budget_cap"])
                if budget_used + subsidy_consumed > budget_cap:
                    raise CampaignConflictError(
                        f"活动 {camp['campaign_id']} 预算不足: cap={budget_cap}, used={budget_used}, need={subsidy_consumed}"
                    )
                conn.execute(
                    """
                    INSERT INTO campaign_usages(
                        campaign_id, order_id, coupon_id, subsidy_amount,
                        status, recorded_at, recorded_at_utc
                    ) VALUES (?, ?, ?, ?, 'USED', ?, ?)
                    """,
                    (
                        camp["campaign_id"],
                        order_id,
                        coupon_id,
                        fmt_amount(subsidy_consumed, decimals),
                        recorded_at,
                        recorded_at_utc,
                    ),
                )

            if bound:
                conn.execute(
                    "UPDATE coupons SET status = 'USED', used_by_order_id = ? WHERE coupon_id = ?",
                    (order_id, coupon_id),
                )

            # 在命中品类的正金额商品行之间按行原价比例分摊（零尾差闭合）
            allowed_set = {str(x) for x in allowed_cats} if allowed_cats else None
            eligible_indices = [
                i
                for i, ln in enumerate(lines)
                if line_grosses[i] > ZERO and (allowed_set is None or ln["category"] in allowed_set)
            ]
            if not eligible_indices:
                raise CampaignConflictError("订单中没有满足优惠券适用类目的商品行")

            weights = [line_grosses[i] for i in eligible_indices]
            p_shares = allocate_proportional(p_total, weights, decimals)
            a_shares = allocate_proportional(a_total, weights, decimals)
            m_shares = allocate_proportional(m_total, weights, decimals)
            for idx_pos, li in enumerate(eligible_indices):
                allocs[li].platform_subsidy += p_shares[idx_pos]
                allocs[li].agent_subsidy += a_shares[idx_pos]
                allocs[li].merchant_discount += m_shares[idx_pos]

        return allocs

    def release_order_coupons(self, conn: sqlite3.Connection, order_id: str) -> None:
        """订单在 BEFORE_ACCEPT 无责取消时，退回已核销单次券并释放活动预算占用。"""
        conn.execute(
            "UPDATE campaign_usages SET status = 'REFUNDED' WHERE order_id = ? AND status = 'USED'",
            (order_id,),
        )
        conn.execute(
            "UPDATE coupons SET status = 'ISSUED', used_by_order_id = NULL WHERE used_by_order_id = ? AND status = 'USED'",
            (order_id,),
        )
