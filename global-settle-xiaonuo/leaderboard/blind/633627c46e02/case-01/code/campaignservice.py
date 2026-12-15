# -*- coding: utf-8 -*-
"""营销活动域服务（#13–#15）：活动池创建、预算状态查询与单次券发放绑定。"""
from __future__ import annotations

import json

from db import DatabaseManager
from errors import bad_request, not_found
from money import fmt, parse_dec


class CampaignService:
    def __init__(self, dbm: DatabaseManager) -> None:
        self.dbm = dbm

    # ---------------- #13 创建或更新联合营销活动池 ----------------
    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = payload.get("campaign_id")
        country = payload.get("country")
        currency = payload.get("currency")
        if not campaign_id:
            raise bad_request("MISSING_FIELD", "missing field: campaign_id")
        if not currency:
            raise bad_request("MISSING_FIELD", "missing field: currency")
        try:
            budget_cap = parse_dec(payload.get("budget_cap", "0"), "budget_cap")
            p = parse_dec(payload.get("platform_ratio", "0"), "platform_ratio")
            a = parse_dec(payload.get("agent_ratio", "0"), "agent_ratio")
            m = parse_dec(payload.get("merchant_ratio", "0"), "merchant_ratio")
            min_order = payload.get("min_order_amount")
            if min_order is not None:
                parse_dec(min_order, "min_order_amount")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))
        if p + a + m != parse_dec("1"):
            raise bad_request("INVALID_RATIOS", "platform+agent+merchant ratios must sum to 1")
        if budget_cap < 0:
            raise bad_request("INVALID_AMOUNT", "budget_cap must be >= 0")

        with self.dbm.transaction() as conn:
            existing = conn.execute(
                "SELECT budget_used, orders_count FROM campaigns WHERE campaign_id = ?",
                (str(campaign_id),),
            ).fetchone()
            used, count = ("0", 0)
            if existing is not None:
                used, count = existing["budget_used"], existing["orders_count"]
            conn.execute(
                """INSERT OR REPLACE INTO campaigns
                   (campaign_id, country, currency, budget_cap, budget_used,
                    platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                    allowed_categories_json, effective_from, effective_to, orders_count)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (str(campaign_id), country, str(currency), str(payload.get("budget_cap", "0")), used,
                 str(p), str(a), str(m),
                 str(min_order) if min_order is not None else None,
                 json.dumps(payload.get("allowed_categories") or [], ensure_ascii=False),
                 payload.get("effective_from"), payload.get("effective_to"), count),
            )
        return 200, {"ok": True, "campaign_id": str(campaign_id),
                     "budget_cap": str(payload.get("budget_cap", "0"))}

    # ---------------- #14 查询营销活动预算状态 ----------------
    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        with self.dbm.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)
            ).fetchone()
            if row is None:
                raise not_found("CAMPAIGN_NOT_FOUND")
            cap = parse_dec(row["budget_cap"], "budget_cap")
            used = parse_dec(row["budget_used"], "budget_used")
            remaining = cap - used
            decimals = self._currency_decimals(conn, row["currency"])
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": row["currency"],
                "budget_cap": fmt(cap, decimals),
                "budget_used": fmt(used, decimals),
                "budget_remaining": fmt(remaining, decimals),
                "orders_count": int(row["orders_count"]),
            }

    # ---------------- #15 发放绑定单次优惠券 ----------------
    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = payload.get("coupon_id")
        campaign_id = payload.get("campaign_id")
        if not coupon_id:
            raise bad_request("MISSING_FIELD", "missing field: coupon_id")
        if not campaign_id:
            raise bad_request("MISSING_FIELD", "missing field: campaign_id")
        try:
            discount = parse_dec(payload.get("discount_amount", "0"), "discount_amount")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))
        if discount <= 0:
            raise bad_request("INVALID_DISCOUNT", "discount_amount must be > 0")

        with self.dbm.transaction() as conn:
            campaign = conn.execute(
                "SELECT campaign_id FROM campaigns WHERE campaign_id = ?", (str(campaign_id),)
            ).fetchone()
            if campaign is None:
                raise not_found("CAMPAIGN_NOT_FOUND")
            conn.execute(
                """INSERT OR REPLACE INTO coupons
                   (coupon_id, campaign_id, discount_amount, user_id, expires_at, status, bound_at)
                   VALUES (?, ?, ?, ?, ?, 'ISSUED', ?)""",
                (str(coupon_id), str(campaign_id), str(discount), payload.get("user_id"),
                 payload.get("expires_at"), payload.get("recorded_at")),
            )
        return 200, {"ok": True, "coupon_id": str(coupon_id), "campaign_id": str(campaign_id),
                     "status": "ISSUED"}

    @staticmethod
    def _currency_decimals(conn, currency: str) -> int:
        if not currency:
            return 2
        row = conn.execute(
            "SELECT currency_decimals FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)
        ).fetchone()
        return int(row["currency_decimals"]) if row else 2
