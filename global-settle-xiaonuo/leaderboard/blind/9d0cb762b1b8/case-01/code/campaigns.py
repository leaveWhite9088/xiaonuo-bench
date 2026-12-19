# -*- coding: utf-8 -*-
"""联合营销活动池与单次核销券（三方出资 + 硬预算上限防扣穿）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from money import parse_decimal, to_minor, fmt_minor, AmountError
from timeutil import parse_iso

ZERO = Decimal(0)


class CampaignError(ValueError):
    """营销活动/券的非法或不可用状态。"""


class BudgetExhausted(CampaignError):
    """活动预算不足以支付当单补贴（对应 HTTP 409）。"""


def _ratios(payload: dict) -> tuple[Decimal, Decimal, Decimal]:
    p = parse_decimal(payload.get("platform_ratio", "0"), "platform_ratio")
    a = parse_decimal(payload.get("agent_ratio", "0"), "agent_ratio")
    if p < 0 or a < 0 or p + a > 1:
        raise CampaignError("出资比例非法：需满足 0 <= platform+agent <= 1")
    m = parse_decimal(payload.get("merchant_ratio", "1"), "merchant_ratio")
    if m < 0:
        raise CampaignError("merchant_ratio 不能为负")
    return p, a, m


def upsert_campaign(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    campaign_id = payload.get("campaign_id")
    if not campaign_id:
        return 400, {"ok": False, "error": "CAMPAIGN_ID_REQUIRED"}
    country = payload.get("country")
    if not country:
        return 400, {"ok": False, "error": "COUNTRY_REQUIRED"}
    try:
        p, a, m = _ratios(payload)
        cap = parse_decimal(payload.get("budget_cap", "0"), "budget_cap")
        if cap < 0:
            return 400, {"ok": False, "error": "INVALID_BUDGET"}
        decimals = 2
        row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if row is not None:
            decimals = int(row["decimals"])
        else:
            from rules_engine import resolve_rule

            rule = resolve_rule(conn, country, payload.get("effective_from"))
            if rule is not None:
                decimals = int(rule["currency_decimals"])
        cap_minor = to_minor(cap, decimals)
        min_order = to_minor(parse_decimal(payload.get("min_order_amount", "0"), "min_order_amount"), decimals)
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    except CampaignError as exc:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN", "detail": str(exc)}

    existing = conn.execute(
        "SELECT budget_used_minor FROM campaigns WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()
    used = int(existing["budget_used_minor"]) if existing else 0
    if cap_minor < used:
        return 409, {"ok": False, "error": "BUDGET_BELOW_USED", "budget_used": fmt_minor(used, decimals)}

    conn.execute(
        "INSERT INTO campaigns(campaign_id, country, currency, decimals, budget_cap_minor, budget_used_minor, "
        "platform_ratio, agent_ratio, merchant_ratio, min_order_minor, allowed_categories, "
        "effective_from, effective_to, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(campaign_id) DO UPDATE SET country=excluded.country, currency=excluded.currency, "
        "budget_cap_minor=excluded.budget_cap_minor, platform_ratio=excluded.platform_ratio, "
        "agent_ratio=excluded.agent_ratio, merchant_ratio=excluded.merchant_ratio, "
        "min_order_minor=excluded.min_order_minor, allowed_categories=excluded.allowed_categories, "
        "effective_from=excluded.effective_from, effective_to=excluded.effective_to, "
        "recorded_at=excluded.recorded_at",
        (
            campaign_id,
            country,
            payload.get("currency") or "EUR",
            decimals,
            cap_minor,
            used,
            format(p, "f"),
            format(a, "f"),
            format(m, "f"),
            min_order,
            json.dumps(payload.get("allowed_categories") or [], ensure_ascii=False),
            payload.get("effective_from"),
            payload.get("effective_to"),
            payload.get("recorded_at") or payload.get("effective_from"),
        ),
    )
    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt_minor(cap_minor, decimals)}


def get_campaign(conn: sqlite3.Connection, campaign_id: str, query: dict) -> tuple[int, dict]:
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": campaign_id}
    decimals = int(row["decimals"])
    used = int(row["budget_used_minor"])
    cap = int(row["budget_cap_minor"])
    orders_count = conn.execute(
        "SELECT COUNT(DISTINCT order_id) AS c FROM order_coupons WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()["c"]
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_minor(cap, decimals),
        "budget_used": fmt_minor(used, decimals),
        "budget_remaining": fmt_minor(cap - used, decimals),
        "orders_count": int(orders_count),
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    coupon_id = payload.get("coupon_id")
    campaign_id = payload.get("campaign_id")
    if not coupon_id or not campaign_id:
        return 400, {"ok": False, "error": "INVALID_COUPON"}
    campaign = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if campaign is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": campaign_id}
    decimals = int(campaign["decimals"])
    try:
        discount = to_minor(parse_decimal(payload.get("discount_amount", "0"), "discount_amount"), decimals)
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if discount <= 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "discount_amount 必须为正"}
    conn.execute(
        "INSERT INTO coupons(coupon_id, campaign_id, discount_minor, decimals, user_id, expires_at, status, "
        "recorded_at) VALUES(?,?,?,?,?,?, 'ISSUED', ?) "
        "ON CONFLICT(coupon_id) DO UPDATE SET campaign_id=excluded.campaign_id, "
        "discount_minor=excluded.discount_minor, decimals=excluded.decimals, "
        "user_id=excluded.user_id, expires_at=excluded.expires_at, "
        "status=CASE WHEN coupons.status = 'USED' THEN coupons.status ELSE 'ISSUED' END",
        (
            coupon_id,
            campaign_id,
            discount,
            decimals,
            payload.get("user_id"),
            payload.get("expires_at"),
            payload.get("recorded_at"),
        ),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def _campaign_row(conn: sqlite3.Connection, campaign_id: str):
    return conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()


def resolve_coupons(
    conn: sqlite3.Connection,
    raw_coupons: list,
    ordered_at: str,
    goods_gross_minor: int,
) -> list[dict]:
    """把下单请求里的券归一化为可直接用于分摊的字典；非法券直接抛错。"""
    normalized: list[dict] = []
    for idx, raw in enumerate(raw_coupons or []):
        if not isinstance(raw, dict):
            raise CampaignError(f"coupons[{idx}] 结构非法")
        coupon_id = raw.get("coupon_id")
        bound = None
        if coupon_id:
            bound = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
            if bound is not None:
                if str(bound["status"]) != "ISSUED":
                    raise CampaignError(f"券 {coupon_id} 状态不可用: {bound['status']}")
                expires = bound["expires_at"]
                if expires and parse_iso_safe(expires) <= parse_iso_safe(ordered_at):
                    raise CampaignError(f"券 {coupon_id} 已过期")
        campaign_id = raw.get("campaign_id") or (bound["campaign_id"] if bound is not None else None)
        campaign = _campaign_row(conn, campaign_id) if campaign_id else None
        if campaign is not None:
            if campaign["effective_from"] and parse_iso_safe(ordered_at) < parse_iso_safe(campaign["effective_from"]):
                raise CampaignError(f"活动 {campaign_id} 尚未生效")
            if campaign["effective_to"] and parse_iso_safe(ordered_at) > parse_iso_safe(campaign["effective_to"]):
                raise CampaignError(f"活动 {campaign_id} 已结束")
            if int(campaign["min_order_minor"]) > goods_gross_minor:
                raise CampaignError(f"活动 {campaign_id} 未达最低订单金额")
        decimals = int(campaign["decimals"]) if campaign is not None else (
            int(bound["decimals"]) if bound is not None else 2
        )
        if bound is not None and raw.get("discount_amount") is None:
            discount = int(bound["discount_minor"])
        else:
            try:
                discount = to_minor(parse_decimal(raw.get("discount_amount", "0"), "discount_amount"), decimals)
            except AmountError as exc:
                raise CampaignError(str(exc)) from exc
        if discount <= 0:
            raise CampaignError(f"coupons[{idx}] 折扣金额必须为正")
        if campaign is not None:
            p = parse_decimal(campaign["platform_ratio"], "platform_ratio")
            a = parse_decimal(campaign["agent_ratio"], "agent_ratio")
            allowed = json.loads(campaign["allowed_categories"] or "[]")
        else:
            p = parse_decimal(raw.get("platform_ratio", "0"), "platform_ratio")
            a = parse_decimal(raw.get("agent_ratio", "0"), "agent_ratio")
            allowed = raw.get("allowed_categories") or []
        if raw.get("platform_ratio") is not None and bound is not None:
            p = parse_decimal(raw["platform_ratio"], "platform_ratio")
        if raw.get("agent_ratio") is not None and bound is not None:
            a = parse_decimal(raw["agent_ratio"], "agent_ratio")
        if raw.get("allowed_categories"):
            allowed = raw["allowed_categories"]
        platform_minor = int((Decimal(discount) * p).to_integral_value(rounding="ROUND_HALF_UP"))
        agent_minor = int((Decimal(discount) * a).to_integral_value(rounding="ROUND_HALF_UP"))
        merchant_minor = discount - platform_minor - agent_minor
        normalized.append(
            {
                "coupon_id": coupon_id,
                "campaign_id": campaign_id,
                "_discount_minor": discount,
                "_platform_minor": platform_minor,
                "_agent_minor": agent_minor,
                "_merchant_minor": merchant_minor,
                "_allowed_categories": list(allowed or []),
                "_decimals": decimals,
            }
        )
    return normalized


def parse_iso_safe(value):
    from timeutil import parse_iso

    return parse_iso(value)


def consume_budget(conn: sqlite3.Connection, campaign_id: str | None, amount_minor: int) -> None:
    """原子扣减活动预算；不足则抛 BudgetExhausted（绝不扣穿）。"""
    if not campaign_id or amount_minor <= 0:
        return
    cur = conn.execute(
        "UPDATE campaigns SET budget_used_minor = budget_used_minor + ? "
        "WHERE campaign_id = ? AND budget_used_minor + ? <= budget_cap_minor",
        (amount_minor, campaign_id, amount_minor),
    )
    if cur.rowcount == 0:
        raise BudgetExhausted(f"活动 {campaign_id} 预算不足，拒绝下单")


def refund_budget(conn: sqlite3.Connection, campaign_id: str | None, amount_minor: int) -> None:
    if not campaign_id or amount_minor <= 0:
        return
    conn.execute(
        "UPDATE campaigns SET budget_used_minor = MAX(0, budget_used_minor - ?) WHERE campaign_id = ?",
        (amount_minor, campaign_id),
    )


def mark_coupons_used(conn: sqlite3.Connection, coupons: list[dict], order_id: str) -> None:
    for coupon in coupons:
        coupon_id = coupon.get("coupon_id")
        if coupon_id:
            conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, coupon_id),
            )


def release_coupons(conn: sqlite3.Connection, order_id: str) -> None:
    """无责取消时把本单用掉的券退回可用状态。"""
    rows = conn.execute(
        "SELECT coupon_id FROM order_coupons WHERE order_id = ? AND coupon_id IS NOT NULL", (order_id,)
    ).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL "
            "WHERE coupon_id = ? AND status = 'USED'",
            (row["coupon_id"],),
        )
