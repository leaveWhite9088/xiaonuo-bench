# -*- coding: utf-8 -*-
"""联合营销活动预算池与单次核销券。

预算口径：平台与代理承担的补贴之和计入 budget_used；下单时在同一个写事务内
「校验剩余预算 → 扣减 → 落使用明细」，高并发抢单也绝不可能把预算扣穿。
全额无责取消（BEFORE_ACCEPT / 平台责任）时退还预算并把券退回可用状态。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from errors import bad_request, conflict, not_found
from money import ONE, ZERO, AmountError, fmt, parse_amount, quantize
from pricing import RATIO_TOLERANCE, CouponSpec

COUPON_ISSUED = "ISSUED"
COUPON_USED = "USED"


def _dec(value: Any, field: str) -> Decimal:
    try:
        return parse_amount(value, field)
    except AmountError as exc:
        raise bad_request(str(exc)) from exc


def upsert_campaign(conn, payload: dict, decimals: int = 2) -> dict:
    campaign_id = (payload.get("campaign_id") or "").strip()
    if not campaign_id:
        raise bad_request("campaign_id 缺失")
    budget_cap = _dec(payload.get("budget_cap"), "budget_cap")
    platform_ratio = _dec(payload.get("platform_ratio"), "platform_ratio")
    agent_ratio = _dec(payload.get("agent_ratio", "0"), "agent_ratio")
    merchant_ratio = _dec(payload.get("merchant_ratio"), "merchant_ratio")
    total_ratio = platform_ratio + agent_ratio + merchant_ratio
    if abs(total_ratio - ONE) > RATIO_TOLERANCE:
        raise bad_request(
            f"三方出资比例之和必须为 1，当前为 {total_ratio}", "INVALID_RATIO"
        )
    min_order = payload.get("min_order_amount")
    min_order = str(_dec(min_order, "min_order_amount")) if min_order is not None else None
    categories = payload.get("allowed_categories")
    if categories is not None and not isinstance(categories, list):
        raise bad_request("allowed_categories 必须是数组")

    conn.execute(
        """INSERT INTO campaigns
           (campaign_id, country, currency, budget_cap, platform_ratio, agent_ratio, merchant_ratio,
            min_order_amount, allowed_categories, effective_from, effective_to, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(campaign_id) DO UPDATE SET
             country = excluded.country, currency = excluded.currency,
             budget_cap = excluded.budget_cap, platform_ratio = excluded.platform_ratio,
             agent_ratio = excluded.agent_ratio, merchant_ratio = excluded.merchant_ratio,
             min_order_amount = excluded.min_order_amount,
             allowed_categories = excluded.allowed_categories,
             effective_from = excluded.effective_from, effective_to = excluded.effective_to,
             recorded_at = excluded.recorded_at""",
        (
            campaign_id,
            (payload.get("country") or "").upper() or None,
            (payload.get("currency") or "").upper() or None,
            str(budget_cap), str(platform_ratio), str(agent_ratio), str(merchant_ratio),
            min_order,
            json.dumps([str(c).upper() for c in categories], ensure_ascii=False) if categories else None,
            payload["_effective_from"],
            payload["_effective_to"],
            payload["_recorded_at"],
        ),
    )
    return {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt(budget_cap, decimals)}


def get_campaign(conn, campaign_id: str | None):
    if not campaign_id:
        return None
    return conn.execute(
        "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()


def campaign_status(conn, campaign_id: str, as_of: str | None, decimals: int) -> dict:
    row = get_campaign(conn, campaign_id)
    if row is None:
        raise not_found(f"营销活动不存在: {campaign_id}", "CAMPAIGN_NOT_FOUND")
    cap = parse_amount(row["budget_cap"], "budget_cap")
    if as_of:
        usages = conn.execute(
            """SELECT platform_amount, agent_amount, refunded, created_at, refunded_at
               FROM campaign_usages WHERE campaign_id = ? AND created_at <= ?""",
            (campaign_id, as_of),
        ).fetchall()
        used = ZERO
        count = 0
        for usage in usages:
            refunded_at = usage["refunded_at"]
            if usage["refunded"] and refunded_at and refunded_at <= as_of:
                continue
            used += parse_amount(usage["platform_amount"], "platform_amount")
            used += parse_amount(usage["agent_amount"], "agent_amount")
            count += 1
    else:
        used = parse_amount(row["budget_used"], "budget_used")
        count = int(row["orders_count"])
    remaining = cap - used
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt(cap, decimals),
        "budget_used": fmt(used, decimals),
        "budget_remaining": fmt(remaining, decimals),
        "orders_count": count,
    }


def bind_coupon(conn, payload: dict) -> dict:
    coupon_id = (payload.get("coupon_id") or "").strip()
    if not coupon_id:
        raise bad_request("coupon_id 缺失")
    campaign_id = (payload.get("campaign_id") or "").strip() or None
    if campaign_id and get_campaign(conn, campaign_id) is None:
        raise not_found(f"营销活动不存在: {campaign_id}", "CAMPAIGN_NOT_FOUND")
    discount = _dec(payload.get("discount_amount"), "discount_amount")
    conn.execute(
        """INSERT INTO coupons (coupon_id, campaign_id, discount_amount, user_id, expires_at,
                                status, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(coupon_id) DO UPDATE SET
             campaign_id = excluded.campaign_id, discount_amount = excluded.discount_amount,
             user_id = excluded.user_id, expires_at = excluded.expires_at,
             status = excluded.status, recorded_at = excluded.recorded_at""",
        (
            coupon_id, campaign_id, str(discount), payload.get("user_id"),
            payload["_expires_at"], COUPON_ISSUED, payload["_recorded_at"],
        ),
    )
    return {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": COUPON_ISSUED}


def resolve_coupons(conn, raw_coupons: list, ordered_at: str, currency: str,
                    goods_gross: Decimal, decimals: int) -> list[CouponSpec]:
    """把请求里的券解析成可计算的 CouponSpec，并完成活动/券的适用性校验。"""
    specs: list[CouponSpec] = []
    for raw in raw_coupons:
        if not isinstance(raw, dict):
            raise bad_request("coupons 元素必须是对象")
        coupon_id = (raw.get("coupon_id") or "").strip() or None
        campaign_id = (raw.get("campaign_id") or "").strip() or None
        bound = None
        if coupon_id:
            bound = conn.execute(
                "SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)
            ).fetchone()
            if bound is not None:
                if bound["status"] != COUPON_ISSUED:
                    raise conflict(f"券 {coupon_id} 已使用，不可重复核销", "COUPON_ALREADY_USED")
                if bound["expires_at"] and bound["expires_at"] < ordered_at:
                    raise conflict(f"券 {coupon_id} 已过期", "COUPON_EXPIRED")
                campaign_id = campaign_id or bound["campaign_id"]
        campaign = get_campaign(conn, campaign_id) if campaign_id else None
        if campaign_id and campaign is None:
            raise not_found(f"营销活动不存在: {campaign_id}", "CAMPAIGN_NOT_FOUND")
        if campaign is not None:
            if campaign["currency"] and campaign["currency"] != currency:
                raise bad_request(
                    f"活动币种 {campaign['currency']} 与订单结算币种 {currency} 不一致",
                    "CAMPAIGN_CURRENCY_MISMATCH",
                )
            if campaign["effective_from"] > ordered_at:
                raise conflict("活动尚未生效", "CAMPAIGN_NOT_EFFECTIVE")
            if campaign["effective_to"] and campaign["effective_to"] <= ordered_at:
                raise conflict("活动已结束", "CAMPAIGN_EXPIRED")
            if campaign["min_order_amount"]:
                min_amount = parse_amount(campaign["min_order_amount"], "min_order_amount")
                if goods_gross < min_amount:
                    raise conflict(
                        f"订单商品金额 {goods_gross} 未达到活动门槛 {min_amount}",
                        "CAMPAIGN_MIN_ORDER",
                    )

        discount_raw = raw.get("discount_amount")
        if discount_raw is None and bound is not None:
            discount_raw = bound["discount_amount"]
        if discount_raw is None:
            raise bad_request("券缺少 discount_amount")
        discount = _dec(discount_raw, "discount_amount")

        def ratio(key: str, fallback: Any = None) -> Decimal | None:
            value = raw.get(key)
            if value is None and campaign is not None:
                value = campaign[key]
            if value is None:
                value = fallback
            return None if value is None else _dec(value, key)

        agent_ratio = ratio("agent_ratio", "0") or ZERO
        merchant_ratio = ratio("merchant_ratio")
        platform_ratio = ratio("platform_ratio")
        if merchant_ratio is None:
            merchant_ratio = ZERO
        if platform_ratio is None:
            platform_ratio = ONE - agent_ratio - merchant_ratio
        total = platform_ratio + agent_ratio + merchant_ratio
        if abs(total - ONE) > RATIO_TOLERANCE:
            raise bad_request(f"券三方出资比例之和必须为 1，当前为 {total}", "INVALID_RATIO")

        categories = raw.get("allowed_categories")
        if categories is None and campaign is not None and campaign["allowed_categories"]:
            categories = json.loads(campaign["allowed_categories"])

        specs.append(CouponSpec(
            coupon_id=coupon_id,
            campaign_id=campaign_id,
            discount=quantize(discount, decimals),
            platform_ratio=platform_ratio,
            agent_ratio=agent_ratio,
            merchant_ratio=merchant_ratio,
            allowed_categories=[str(c).upper() for c in categories] if categories else None,
        ))
    return specs


def consume(conn, order_id: str, specs: list[CouponSpec], recorded_at: str, decimals: int) -> None:
    """扣减活动预算并把券置为已使用；预算不足当场拒绝，绝不透支。"""
    for spec in specs:
        platform_amount = quantize(spec.discount * spec.platform_ratio, decimals)
        agent_amount = quantize(spec.discount * spec.agent_ratio, decimals)
        merchant_amount = spec.discount - platform_amount - agent_amount
        if spec.campaign_id:
            row = get_campaign(conn, spec.campaign_id)
            if row is None:
                raise not_found(f"营销活动不存在: {spec.campaign_id}", "CAMPAIGN_NOT_FOUND")
            used = parse_amount(row["budget_used"], "budget_used")
            cap = parse_amount(row["budget_cap"], "budget_cap")
            need = platform_amount + agent_amount
            if used + need > cap:
                raise conflict(
                    f"活动 {spec.campaign_id} 剩余预算 {cap - used} 不足以支付本单补贴 {need}",
                    "CAMPAIGN_BUDGET_EXHAUSTED",
                )
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 WHERE campaign_id = ?",
                (str(used + need), spec.campaign_id),
            )
        conn.execute(
            """INSERT INTO campaign_usages
               (campaign_id, order_id, coupon_id, discount_amount, platform_amount,
                agent_amount, merchant_amount, refunded, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)""",
            (
                spec.campaign_id, order_id, spec.coupon_id, str(spec.discount),
                str(platform_amount), str(agent_amount), str(merchant_amount), recorded_at,
            ),
        )
        if spec.coupon_id:
            conn.execute(
                "UPDATE coupons SET status = ?, used_order_id = ?, used_at = ? WHERE coupon_id = ?",
                (COUPON_USED, order_id, recorded_at, spec.coupon_id),
            )


def refund_usage(conn, order_id: str, recorded_at: str) -> None:
    """全额无责取消：退还活动预算并把单次券退回可用状态。"""
    rows = conn.execute(
        "SELECT * FROM campaign_usages WHERE order_id = ? AND refunded = 0", (order_id,)
    ).fetchall()
    for row in rows:
        if row["campaign_id"]:
            campaign = get_campaign(conn, row["campaign_id"])
            if campaign is not None:
                used = parse_amount(campaign["budget_used"], "budget_used")
                back = (parse_amount(row["platform_amount"], "platform_amount")
                        + parse_amount(row["agent_amount"], "agent_amount"))
                new_used = used - back
                if new_used < ZERO:
                    new_used = ZERO
                conn.execute(
                    """UPDATE campaigns SET budget_used = ?,
                       orders_count = CASE WHEN orders_count > 0 THEN orders_count - 1 ELSE 0 END
                       WHERE campaign_id = ?""",
                    (str(new_used), row["campaign_id"]),
                )
        conn.execute(
            "UPDATE campaign_usages SET refunded = 1, refunded_at = ? WHERE id = ?",
            (recorded_at, row["id"]),
        )
        if row["coupon_id"]:
            conn.execute(
                "UPDATE coupons SET status = ?, used_order_id = NULL, used_at = NULL WHERE coupon_id = ?",
                (COUPON_ISSUED, row["coupon_id"]),
            )
