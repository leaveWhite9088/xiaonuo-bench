# -*- coding: utf-8 -*-
"""三方联合营销：活动池预算硬上限、单次券生命周期与多税率品类优惠分摊。

预算口径：仅平台 + 代理出资比例之和计入活动 budget_used（商家自担不占预算）；
下单时在 IMMEDIATE 事务内"检查 + 预占"，并发下绝不扣穿；全额无责取消时全额回退。
分摊口径：按命中行（allowed_categories 限定或全部正金额行）原价占比逐券顺序分摊，
尾差归最后一行，保证各行分摊之和严格等于券面折扣。
"""
from __future__ import annotations

import json
from decimal import Decimal

from db import check_stage_fault
from errors import bad_request, conflict, not_found
from money import ZERO, dec_str, parse_dec, q
from timeutil import ts


class CouponBook:
    """一次下单的优惠券解析与预算预占（在 create 事务内调用）。"""

    def __init__(self, conn, rule_decimals: int) -> None:
        self.conn = conn
        self.decimals = rule_decimals
        self.reservations: list[dict] = []   # [{campaign_id, coupon_id, discount, subsidy_plat, subsidy_agent, subsidy_merchant}]
        self.total_borne: dict[str, Decimal] = {}  # line_id -> merchant 出资额

    def resolve(self, coupons: list, lines: list[dict], ordered_at, order_currency: str) -> None:
        line_gross = {str(l.get("line_id")): parse_dec(l.get("unit_price", "0"), "unit_price") * self._qty(l)
                      for l in lines}
        remaining_gross = dict(line_gross)

        for cp in coupons or []:
            coupon_id = cp.get("coupon_id")
            bound = None
            if coupon_id:
                row = self.conn.execute(
                    "SELECT * FROM coupons WHERE coupon_id = ?", (str(coupon_id),)
                ).fetchone()
                bound = dict(row) if row else None

            if bound is not None:
                if bound["status"] == "USED":
                    raise conflict("COUPON_ALREADY_USED", f"coupon {coupon_id} already used")
                exp = ts(bound["expires_at"] or "")
                if exp and ordered_at and ts(ordered_at) and exp < ts(ordered_at):
                    raise conflict("COUPON_EXPIRED", f"coupon {coupon_id} expired")
                discount = parse_dec(bound["discount_amount"], "discount_amount")
                campaign_id = bound["campaign_id"]
            else:
                discount = parse_dec(cp.get("discount_amount", "0"), "discount_amount")
                campaign_id = cp.get("campaign_id")

            campaign = None
            if campaign_id:
                crow = self.conn.execute(
                    "SELECT * FROM campaigns WHERE campaign_id = ?", (str(campaign_id),)
                ).fetchone()
                if crow is None:
                    raise not_found("CAMPAIGN_NOT_FOUND", f"campaign {campaign_id} not found")
                campaign = dict(crow)

            if campaign is not None:
                self._check_window_and_minimum(campaign, sum(remaining_gross.values(), ZERO), ordered_at)
                p_ratio = parse_dec(campaign["platform_ratio"], "platform_ratio")
                a_ratio = parse_dec(campaign["agent_ratio"], "agent_ratio")
                m_ratio = parse_dec(campaign["merchant_ratio"], "merchant_ratio")
                allowed = set(json.loads(campaign["allowed_categories_json"] or "[]"))
                if campaign["currency"] and order_currency and campaign["currency"] != order_currency:
                    raise bad_request("CURRENCY_MISMATCH", "campaign currency mismatch")
            else:
                p_ratio = parse_dec(cp.get("platform_ratio", "0"), "platform_ratio")
                a_ratio = parse_dec(cp.get("agent_ratio", "0.00"), "agent_ratio")
                m_ratio = parse_dec(cp.get("merchant_ratio", "0"), "merchant_ratio")
                allowed = set(cp.get("allowed_categories") or [])

            if p_ratio + a_ratio + m_ratio != Decimal("1"):
                raise bad_request("INVALID_RATIOS", "platform+agent+merchant ratios must sum to 1")
            if discount <= 0:
                raise bad_request("INVALID_DISCOUNT", "discount_amount must be > 0")

            eligible = [lid for lid, g in remaining_gross.items()
                        if g > 0 and (not allowed or self._line_category(lines, lid) in allowed)]
            if not eligible:
                raise conflict("COUPON_NOT_APPLICABLE", "no eligible lines for coupon")

            discount = min(discount, sum(remaining_gross[lid] for lid in eligible))
            base = sum(remaining_gross[lid] for lid in eligible)
            allocated = ZERO
            plat_total = agent_total = merch_total = ZERO
            for i, lid in enumerate(eligible):
                if i == len(eligible) - 1:
                    share = q(discount - allocated, self.decimals)  # 尾差归末行闭合
                else:
                    share = q(discount * remaining_gross[lid] / base, self.decimals)
                    allocated += share
                remaining_gross[lid] -= share
                merch = q(share * m_ratio, self.decimals)
                plat = q(share * p_ratio, self.decimals)
                agent = share - merch - plat  # 出资三方之和严格等于行折扣
                self.total_borne[lid] = self.total_borne.get(lid, ZERO) + merch
                plat_total += plat
                agent_total += agent
                merch_total += merch

            subsidy = plat_total + agent_total
            if campaign is not None:
                used = parse_dec(campaign["budget_used"], "budget_used")
                cap = parse_dec(campaign["budget_cap"], "budget_cap")
                if used + subsidy > cap:
                    raise conflict("INSUFFICIENT_BUDGET",
                                   f"campaign {campaign_id} remaining budget insufficient")
                check_stage_fault("FAIL_MID_BUDGET")
                self.conn.execute(
                    "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 WHERE campaign_id = ?",
                    (dec_str(used + subsidy), campaign["campaign_id"]),
                )
            if bound is not None:
                self.conn.execute(
                    "UPDATE coupons SET status = 'USED' WHERE coupon_id = ?", (bound["coupon_id"],)
                )
            self.reservations.append({
                "campaign_id": campaign["campaign_id"] if campaign else campaign_id,
                "coupon_id": str(coupon_id) if coupon_id else None,
                "discount": dec_str(discount),
                "subsidy_plat": dec_str(plat_total),
                "subsidy_agent": dec_str(agent_total),
                "subsidy_merchant": dec_str(merch_total),
            })

    @staticmethod
    def _qty(line: dict) -> int:
        v = line.get("qty", 1)
        if isinstance(v, float) and v == int(v):
            v = int(v)
        return v if isinstance(v, int) else 1

    @staticmethod
    def _line_category(lines: list[dict], line_id: str) -> str:
        for l in lines:
            if str(l.get("line_id")) == line_id:
                return str(l.get("category") or "DEFAULT")
        return "DEFAULT"

    def _check_window_and_minimum(self, campaign: dict, goods_gross, ordered_at) -> None:
        at = ts(ordered_at) if ordered_at else None
        eff_from = ts(campaign["effective_from"] or "")
        eff_to = ts(campaign["effective_to"] or "")
        if at is not None:
            if eff_from and at < eff_from:
                raise conflict("CAMPAIGN_NOT_ACTIVE", "campaign not started")
            if eff_to and at > eff_to:
                raise conflict("CAMPAIGN_NOT_ACTIVE", "campaign ended")
        if campaign["min_order_amount"]:
            min_amt = parse_dec(campaign["min_order_amount"], "min_order_amount")
            if goods_gross < min_amt:
                raise conflict("CAMPAIGN_MIN_ORDER_NOT_MET",
                               f"order below campaign minimum {campaign['min_order_amount']}")

    def refund_reservation(self, factor: Decimal, restore_coupon: bool) -> None:
        """取消时按留存比例回退预算：平台+代理补贴只对实际留存部分消耗。"""
        refund_reservations(self.conn, self.reservations, factor, restore_coupon, self.decimals)


def refund_reservations(conn, reservations: list[dict], factor: Decimal, restore_coupon: bool,
                        decimals: int) -> None:
    """取消结算后的预算回退：平台+代理补贴仅对留存部分(f)真实消耗，余量还回预算池。"""
    for res in reservations:
        plat = parse_dec(res.get("subsidy_plat", "0"), "subsidy_plat")
        agent = parse_dec(res.get("subsidy_agent", "0"), "subsidy_agent")
        give_back = q((plat + agent) * (Decimal("1") - factor), decimals)
        if give_back > 0 and res.get("campaign_id"):
            row = conn.execute(
                "SELECT budget_used FROM campaigns WHERE campaign_id = ?", (res["campaign_id"],)
            ).fetchone()
            if row is not None:
                used = max(parse_dec(row["budget_used"], "budget_used") - give_back, ZERO)
                conn.execute(
                    "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                    (dec_str(used), res["campaign_id"]),
                )
        if restore_coupon and res.get("coupon_id"):
            conn.execute(
                "UPDATE coupons SET status = 'ISSUED' WHERE coupon_id = ?", (res["coupon_id"],)
            )


def load_reservations(conn, order_id: str) -> list[dict]:
    row = conn.execute(
        "SELECT campaign_refs_json FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    if row is None or not row["campaign_refs_json"]:
        return []
    return json.loads(row["campaign_refs_json"])
