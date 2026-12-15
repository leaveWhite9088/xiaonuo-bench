# -*- coding: utf-8 -*-
"""三方联合营销活动预算池与单次核销优惠券模块（#13–#15）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from money import ONE, ZERO, fmt_amount, parse_decimal, quantize_amount, ts_le, ts_lt
from rules import get_currency_decimals


def upsert_campaign(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    effective_to = payload.get("effective_to")
    if effective_to is not None:
        effective_to = str(effective_to).strip() or None
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()
    allowed_categories = [str(c).strip().upper() for c in (payload.get("allowed_categories") or [])]

    try:
        budget_cap = parse_decimal(payload.get("budget_cap"), "budget_cap")
        p_ratio = parse_decimal(payload.get("platform_ratio", "0"), "platform_ratio")
        a_ratio = parse_decimal(payload.get("agent_ratio", "0"), "agent_ratio")
        m_ratio = parse_decimal(payload.get("merchant_ratio", "0"), "merchant_ratio")
        min_order_amount = parse_decimal(payload.get("min_order_amount", "0"), "min_order_amount")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_AMOUNT", "detail": str(exc)}

    if not campaign_id or not country or not currency or not effective_from:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}
    if budget_cap < ZERO or p_ratio + a_ratio + m_ratio != ONE:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_RATIOS"}

    decimals = get_currency_decimals(conn, currency)
    existing = conn.execute("SELECT campaign_id FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if existing:
        conn.execute(
            """
            UPDATE campaigns SET
                country = ?, currency = ?, budget_cap = ?,
                platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                min_order_amount = ?, allowed_categories_json = ?,
                effective_from = ?, effective_to = ?, recorded_at = ?
            WHERE campaign_id = ?
            """,
            (
                country,
                currency,
                fmt_amount(budget_cap, decimals),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                fmt_amount(min_order_amount, decimals),
                json.dumps(allowed_categories, ensure_ascii=False),
                effective_from,
                effective_to,
                recorded_at,
                campaign_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO campaigns (
                campaign_id, country, currency, budget_cap, budget_used,
                platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                allowed_categories_json, effective_from, effective_to, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                country,
                currency,
                fmt_amount(budget_cap, decimals),
                fmt_amount(ZERO, decimals),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                fmt_amount(min_order_amount, decimals),
                json.dumps(allowed_categories, ensure_ascii=False),
                effective_from,
                effective_to,
                recorded_at,
            ),
        )
    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt_amount(budget_cap, decimals)}


def get_campaign(conn: sqlite3.Connection, campaign_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None or (as_of is not None and not ts_le(camp["recorded_at"], as_of)):
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    decimals = get_currency_decimals(conn, camp["currency"])
    cap = parse_decimal(camp["budget_cap"], "budget_cap")

    usages = conn.execute(
        "SELECT order_id, amount_used, status, recorded_at FROM campaign_usages WHERE campaign_id = ?",
        (campaign_id,),
    ).fetchall()
    used = ZERO
    orders_set = set()
    for u in usages:
        if as_of is not None and not ts_le(u["recorded_at"], as_of):
            continue
        if u["status"] == "USED":
            used += parse_decimal(u["amount_used"], "amount_used")
            orders_set.add(u["order_id"])

    remaining = cap - used
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": camp["currency"],
        "budget_cap": fmt_amount(cap, decimals),
        "budget_used": fmt_amount(used, decimals),
        "budget_remaining": fmt_amount(remaining, decimals),
        "orders_count": len(orders_set),
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    user_id = str(payload.get("user_id") or "").strip() or None
    expires_at = payload.get("expires_at")
    if expires_at is not None:
        expires_at = str(expires_at).strip() or None
    recorded_at = str(payload.get("recorded_at") or "").strip()

    try:
        discount_amount = parse_decimal(payload.get("discount_amount"), "discount_amount")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_COUPON_AMOUNT", "detail": str(exc)}

    if not coupon_id or not campaign_id or discount_amount < ZERO:
        return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}

    camp = conn.execute("SELECT currency FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    existing = conn.execute("SELECT coupon_id, campaign_id, status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "coupon_id": existing["coupon_id"],
            "campaign_id": existing["campaign_id"],
            "status": existing["status"],
        }

    decimals = get_currency_decimals(conn, camp["currency"])
    conn.execute(
        """
        INSERT INTO coupons (coupon_id, campaign_id, discount_amount, user_id, expires_at, status, recorded_at)
        VALUES (?, ?, ?, ?, ?, 'ISSUED', ?)
        """,
        (coupon_id, campaign_id, fmt_amount(discount_amount, decimals), user_id, expires_at, recorded_at),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def reserve_order_coupons(
    conn: sqlite3.Connection,
    order_id: str,
    coupons_input: list[dict[str, Any]],
    lines_gross_total: Decimal,
    ordered_at: str,
    recorded_at: str,
    decimals: int,
) -> tuple[bool, int, dict[str, Any], list[dict[str, Any]]]:
    """在 BEGIN IMMEDIATE 事务内校验并扣减优惠券与活动预算池，防并发超支。"""
    resolved_coupons: list[dict[str, Any]] = []
    for raw_c in coupons_input:
        cid = str(raw_c.get("coupon_id") or "").strip()
        camp_id = str(raw_c.get("campaign_id") or "").strip() or None
        disc_raw = raw_c.get("discount_amount")
        p_ratio_raw = raw_c.get("platform_ratio")
        a_ratio_raw = raw_c.get("agent_ratio")
        m_ratio_raw = raw_c.get("merchant_ratio")
        allowed_cats = raw_c.get("allowed_categories")

        bound = None
        if cid:
            bound = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (cid,)).fetchone()
            if bound is not None:
                if bound["status"] != "ISSUED":
                    return False, 409, {"ok": False, "error": "COUPON_ALREADY_USED", "coupon_id": cid}, []
                if bound["expires_at"] is not None and not ts_le(ordered_at, bound["expires_at"]):
                    return False, 409, {"ok": False, "error": "COUPON_EXPIRED", "coupon_id": cid}, []
                camp_id = camp_id or bound["campaign_id"]
                if disc_raw is None:
                    disc_raw = bound["discount_amount"]

        if disc_raw is None:
            return False, 400, {"ok": False, "error": "MISSING_COUPON_DISCOUNT"}, []
        disc_amt = quantize_amount(parse_decimal(disc_raw, "discount_amount"), decimals)
        if disc_amt < ZERO:
            return False, 400, {"ok": False, "error": "NEGATIVE_COUPON_DISCOUNT"}, []

        if camp_id:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
            if camp is None:
                return False, 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": camp_id}, []
            if not ts_le(camp["effective_from"], ordered_at) or (
                camp["effective_to"] is not None and not ts_lt(ordered_at, camp["effective_to"])
            ):
                return False, 409, {"ok": False, "error": "CAMPAIGN_NOT_ACTIVE", "campaign_id": camp_id}, []
            min_ord = parse_decimal(camp["min_order_amount"], "min_order_amount")
            if lines_gross_total < min_ord:
                return False, 409, {"ok": False, "error": "ORDER_BELOW_CAMPAIGN_MIN", "campaign_id": camp_id}, []

            p_ratio = parse_decimal(p_ratio_raw if p_ratio_raw is not None else camp["platform_ratio"], "platform_ratio")
            a_ratio = parse_decimal(a_ratio_raw if a_ratio_raw is not None else camp["agent_ratio"], "agent_ratio")
            m_ratio = parse_decimal(m_ratio_raw if m_ratio_raw is not None else camp["merchant_ratio"], "merchant_ratio")
            if allowed_cats is None:
                allowed_cats = json.loads(camp["allowed_categories_json"] or "[]")

            budget_cap = parse_decimal(camp["budget_cap"], "budget_cap")
            budget_used = parse_decimal(camp["budget_used"], "budget_used")
            camp_consume = quantize_amount(disc_amt * (p_ratio + a_ratio), decimals)
            if budget_used + camp_consume > budget_cap:
                return False, 409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXCEEDED", "campaign_id": camp_id}, []

            new_used = budget_used + camp_consume
            conn.execute(
                "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                (fmt_amount(new_used, decimals), camp_id),
            )
            conn.execute(
                "INSERT INTO campaign_usages (campaign_id, order_id, amount_used, status, recorded_at) VALUES (?, ?, ?, 'USED', ?)",
                (camp_id, order_id, fmt_amount(camp_consume, decimals), recorded_at),
            )
        else:
            p_ratio = parse_decimal(p_ratio_raw if p_ratio_raw is not None else "1", "platform_ratio")
            a_ratio = parse_decimal(a_ratio_raw if a_ratio_raw is not None else "0", "agent_ratio")
            m_ratio = parse_decimal(m_ratio_raw if m_ratio_raw is not None else "0", "merchant_ratio")
            allowed_cats = allowed_cats or []

        if bound is not None:
            conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, cid),
            )

        resolved_coupons.append({
            "coupon_id": cid,
            "campaign_id": camp_id,
            "discount_amount": fmt_amount(disc_amt, decimals),
            "platform_ratio": str(p_ratio),
            "agent_ratio": str(a_ratio),
            "merchant_ratio": str(m_ratio),
            "allowed_categories": [str(c).strip().upper() for c in (allowed_cats or [])],
        })

    return True, 200, {}, resolved_coupons


def release_order_coupons(conn: sqlite3.Connection, order_id: str) -> None:
    """BEFORE_ACCEPT 无责取消时退回优惠券与活动预算。"""
    usages = conn.execute(
        "SELECT id, campaign_id, amount_used, status FROM campaign_usages WHERE order_id = ? AND status = 'USED'",
        (order_id,),
    ).fetchall()
    for u in usages:
        camp = conn.execute("SELECT currency, budget_used FROM campaigns WHERE campaign_id = ?", (u["campaign_id"],)).fetchone()
        if camp:
            decimals = get_currency_decimals(conn, camp["currency"])
            cur_used = parse_decimal(camp["budget_used"], "budget_used")
            amt = parse_decimal(u["amount_used"], "amount_used")
            new_used = max(ZERO, cur_used - amt)
            conn.execute(
                "UPDATE campaigns SET budget_used = ? WHERE campaign_id = ?",
                (fmt_amount(new_used, decimals), u["campaign_id"]),
            )
        conn.execute("UPDATE campaign_usages SET status = 'RELEASED' WHERE id = ?", (u["id"],))

    conn.execute(
        "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE used_order_id = ? AND status = 'USED'",
        (order_id,),
    )
