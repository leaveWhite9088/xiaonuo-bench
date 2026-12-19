# -*- coding: utf-8 -*-
"""Marketing campaigns, hard-capped budget pools, single-use coupons, and multi-category discount allocation."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from money import (
    ONE,
    ZERO,
    fmt_money,
    json_dumps,
    json_loads,
    normalize_iso,
    parse_decimal,
    quantize_money,
)


def upsert_campaign(conn, payload: dict) -> tuple[int, dict]:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "EUR").strip().upper()
    if not campaign_id or not country:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}

    budget_cap = parse_decimal(payload.get("budget_cap"), None)
    p_ratio = parse_decimal(payload.get("platform_ratio"), ONE) or ZERO
    a_ratio = parse_decimal(payload.get("agent_ratio"), ZERO) or ZERO
    m_ratio = parse_decimal(payload.get("merchant_ratio"), ZERO) or ZERO
    if budget_cap is None or budget_cap < ZERO:
        return 400, {"ok": False, "error": "INVALID_BUDGET_CAP"}
    if p_ratio < ZERO or a_ratio < ZERO or m_ratio < ZERO or (p_ratio + a_ratio + m_ratio) != ONE:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_RATIOS"}

    min_order = parse_decimal(payload.get("min_order_amount"), ZERO) or ZERO
    allowed_cats = [str(c).strip().upper() for c in (payload.get("allowed_categories") or [])]
    eff_from = normalize_iso(payload.get("effective_from")) or "2020-01-01T00:00:00Z"
    eff_to = normalize_iso(payload.get("effective_to")) if payload.get("effective_to") else None
    rec = normalize_iso(payload.get("recorded_at")) or eff_from
    decimals = 0 if currency in ("JPY", "KRW", "VND") else 2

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
                country, currency, fmt_money(budget_cap, decimals),
                str(p_ratio), str(a_ratio), str(m_ratio),
                fmt_money(min_order, decimals), json_dumps(allowed_cats),
                eff_from, eff_to, rec, campaign_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO campaigns(
                campaign_id, country, currency, budget_cap, budget_used, orders_count,
                platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                allowed_categories_json, effective_from, effective_to, recorded_at
            ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id, country, currency, fmt_money(budget_cap, decimals), fmt_money(ZERO, decimals),
                str(p_ratio), str(a_ratio), str(m_ratio), fmt_money(min_order, decimals),
                json_dumps(allowed_cats), eff_from, eff_to, rec,
            ),
        )
    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt_money(budget_cap, decimals)}


def get_campaign(conn, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of = normalize_iso(query.get("as_of")) if query.get("as_of") else None
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
    ccy = row["currency"]
    decimals = 0 if ccy in ("JPY", "KRW", "VND") else 2
    cap = parse_decimal(row["budget_cap"], ZERO) or ZERO
    if as_of:
        usages = conn.execute(
            "SELECT subsidy_amount FROM campaign_usages WHERE campaign_id = ? AND status = 'USED' AND recorded_at <= ?",
            (campaign_id, as_of),
        ).fetchall()
        used = sum((parse_decimal(u["subsidy_amount"], ZERO) or ZERO for u in usages), ZERO)
        orders_count = len(usages)
    else:
        used = parse_decimal(row["budget_used"], ZERO) or ZERO
        orders_count = int(row["orders_count"])
    rem = cap - used
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": ccy,
        "budget_cap": fmt_money(cap, decimals),
        "budget_used": fmt_money(used, decimals),
        "budget_remaining": fmt_money(rem, decimals),
        "orders_count": orders_count,
    }


def bind_coupon(conn, payload: dict) -> tuple[int, dict]:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    discount = parse_decimal(payload.get("discount_amount"), None)
    if not coupon_id or not campaign_id or discount is None or discount <= ZERO:
        return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}

    camp = conn.execute("SELECT currency FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    existing = conn.execute("SELECT status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing:
        return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": existing["status"], "duplicate": True}

    decimals = 0 if camp["currency"] in ("JPY", "KRW", "VND") else 2
    expires_at = normalize_iso(payload.get("expires_at")) if payload.get("expires_at") else None
    rec = normalize_iso(payload.get("recorded_at")) or "2026-01-01T00:00:00Z"
    user_id = payload.get("user_id")

    conn.execute(
        """
        INSERT INTO coupons(coupon_id, campaign_id, discount_amount, user_id, expires_at, status, used_order_id, recorded_at)
        VALUES (?, ?, ?, ?, ?, 'ISSUED', NULL, ?)
        """,
        (coupon_id, campaign_id, fmt_money(discount, decimals), user_id, expires_at, rec),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def reserve_order_coupons(
    conn,
    order_id: str,
    raw_coupons: list[dict[str, Any]],
    goods_gross_total: Decimal,
    ordered_at: str,
    recorded_at: str,
    decimals: int,
) -> tuple[bool, int, dict | None, list[dict[str, Any]]]:
    """Validate and atomically reserve campaign budget & bound coupons.

    Returns (ok, http_status, error_resp, resolved_coupons).
    """
    resolved: list[dict[str, Any]] = []
    if not raw_coupons:
        return True, 200, None, resolved

    for c in raw_coupons:
        coupon_id = str(c.get("coupon_id") or "").strip()
        bound_row = None
        if coupon_id:
            bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()

        if bound_row is not None:
            if bound_row["status"] != "ISSUED":
                return False, 409, {"ok": False, "error": "COUPON_ALREADY_USED", "coupon_id": coupon_id}, []
            if bound_row["expires_at"] and ordered_at > bound_row["expires_at"]:
                return False, 409, {"ok": False, "error": "COUPON_EXPIRED", "coupon_id": coupon_id}, []
            campaign_id = bound_row["campaign_id"]
            discount = quantize_money(parse_decimal(bound_row["discount_amount"], ZERO) or ZERO, decimals)
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if camp is None:
                return False, 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": campaign_id}, []
            p_ratio = parse_decimal(camp["platform_ratio"], ONE) or ZERO
            a_ratio = parse_decimal(camp["agent_ratio"], ZERO) or ZERO
            m_ratio = parse_decimal(camp["merchant_ratio"], ZERO) or ZERO
            allowed_cats = [str(x).upper() for x in (json_loads(camp["allowed_categories_json"], []) or [])]
        else:
            campaign_id = str(c.get("campaign_id") or "").strip() or None
            discount = quantize_money(parse_decimal(c.get("discount_amount"), ZERO) or ZERO, decimals)
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone() if campaign_id else None
            if camp is not None:
                p_ratio = parse_decimal(c.get("platform_ratio"), parse_decimal(camp["platform_ratio"], ONE)) or ZERO
                a_ratio = parse_decimal(c.get("agent_ratio"), parse_decimal(camp["agent_ratio"], ZERO)) or ZERO
                m_ratio = parse_decimal(c.get("merchant_ratio"), parse_decimal(camp["merchant_ratio"], ZERO)) or ZERO
                allowed_cats = [str(x).upper() for x in (c.get("allowed_categories") or json_loads(camp["allowed_categories_json"], []) or [])]
            else:
                p_ratio = parse_decimal(c.get("platform_ratio"), ONE) or ZERO
                a_ratio = parse_decimal(c.get("agent_ratio"), ZERO) or ZERO
                m_ratio = parse_decimal(c.get("merchant_ratio"), ZERO) or ZERO
                allowed_cats = [str(x).upper() for x in (c.get("allowed_categories") or [])]

        if discount <= ZERO:
            continue

        if camp is not None:
            min_ord = parse_decimal(camp["min_order_amount"], ZERO) or ZERO
            if goods_gross_total < min_ord:
                return False, 409, {"ok": False, "error": "ORDER_BELOW_CAMPAIGN_MIN", "campaign_id": campaign_id}, []
            if camp["effective_from"] and ordered_at < camp["effective_from"]:
                return False, 409, {"ok": False, "error": "CAMPAIGN_NOT_ACTIVE", "campaign_id": campaign_id}, []
            if camp["effective_to"] and ordered_at > camp["effective_to"]:
                return False, 409, {"ok": False, "error": "CAMPAIGN_EXPIRED", "campaign_id": campaign_id}, []

            cap = parse_decimal(camp["budget_cap"], ZERO) or ZERO
            used = parse_decimal(camp["budget_used"], ZERO) or ZERO
            p_share = quantize_money(discount * p_ratio, decimals)
            a_share = quantize_money(discount * a_ratio, decimals)
            subsidy = quantize_money(p_share + a_share, decimals)
            if used + subsidy > cap:
                return False, 409, {"ok": False, "error": "CAMPAIGN_BUDGET_EXCEEDED", "campaign_id": campaign_id}, []

            camp_dec = 0 if camp["currency"] in ("JPY", "KRW", "VND") else 2
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 WHERE campaign_id = ?",
                (fmt_money(used + subsidy, camp_dec), campaign_id),
            )
            conn.execute(
                "INSERT INTO campaign_usages(campaign_id, order_id, subsidy_amount, status, recorded_at) VALUES (?, ?, ?, 'USED', ?)",
                (campaign_id, order_id, fmt_money(subsidy, camp_dec), recorded_at),
            )

        if bound_row is not None:
            conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, coupon_id),
            )

        p_share = quantize_money(discount * p_ratio, decimals)
        a_share = quantize_money(discount * a_ratio, decimals)
        m_share = quantize_money(discount - p_share - a_share, decimals)
        resolved.append({
            "coupon_id": coupon_id or None,
            "campaign_id": campaign_id,
            "discount_amount": str(discount),
            "platform_share": str(p_share),
            "agent_share": str(a_share),
            "merchant_share": str(m_share),
            "platform_ratio": str(p_ratio),
            "agent_ratio": str(a_ratio),
            "merchant_ratio": str(m_ratio),
            "allowed_categories": allowed_cats,
        })

    return True, 200, None, resolved


def release_order_coupons(conn, order_id: str) -> None:
    """Restore bound coupons and refund campaign budget on BEFORE_ACCEPT cancel."""
    usages = conn.execute(
        "SELECT id, campaign_id, subsidy_amount FROM campaign_usages WHERE order_id = ? AND status = 'USED'",
        (order_id,),
    ).fetchall()
    for u in usages:
        camp = conn.execute("SELECT budget_used, orders_count, currency FROM campaigns WHERE campaign_id = ?", (u["campaign_id"],)).fetchone()
        if camp:
            camp_dec = 0 if camp["currency"] in ("JPY", "KRW", "VND") else 2
            new_used = max(ZERO, (parse_decimal(camp["budget_used"], ZERO) or ZERO) - (parse_decimal(u["subsidy_amount"], ZERO) or ZERO))
            new_cnt = max(0, int(camp["orders_count"]) - 1)
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
                (fmt_money(new_used, camp_dec), new_cnt, u["campaign_id"]),
            )
        conn.execute("UPDATE campaign_usages SET status = 'RELEASED' WHERE id = ?", (u["id"],))
    conn.execute(
        "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE used_order_id = ?",
        (order_id,),
    )


def allocate_merchant_discounts_to_lines(
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]],
    decimals: int,
) -> tuple[list[Decimal], Decimal, Decimal, Decimal, Decimal]:
    """Allocate merchant-borne coupon discounts across matching lines.

    Returns (per_line_merchant_discount, total_discount, total_plat_share, total_agent_share, total_merch_share).
    """
    n = len(lines)
    per_line_merch = [ZERO] * n
    tot_disc = tot_plat = tot_agent = tot_merch = ZERO

    for c in coupons:
        disc = parse_decimal(c.get("discount_amount"), ZERO) or ZERO
        p_share = parse_decimal(c.get("platform_share"), ZERO) or ZERO
        a_share = parse_decimal(c.get("agent_share"), ZERO) or ZERO
        m_share = parse_decimal(c.get("merchant_share"), ZERO) or ZERO
        allowed = [str(x).upper() for x in (c.get("allowed_categories") or [])]

        tot_disc += disc
        tot_plat += p_share
        tot_agent += a_share
        tot_merch += m_share

        if m_share <= ZERO or n == 0:
            continue

        eligible_idxs = [
            i for i, ln in enumerate(lines)
            if (parse_decimal(ln["line_amount"], ZERO) or ZERO) > ZERO
            and (not allowed or str(ln["category"]).upper() in allowed)
        ]
        if not eligible_idxs:
            eligible_idxs = [
                i for i, ln in enumerate(lines)
                if (parse_decimal(ln["line_amount"], ZERO) or ZERO) > ZERO
            ]
        if not eligible_idxs:
            continue

        total_elig = sum((parse_decimal(lines[i]["line_amount"], ZERO) or ZERO for i in eligible_idxs), ZERO)
        allocated = ZERO
        for pos, idx in enumerate(eligible_idxs):
            if pos == len(eligible_idxs) - 1:
                share = quantize_money(m_share - allocated, decimals)
            else:
                amt = parse_decimal(lines[idx]["line_amount"], ZERO) or ZERO
                share = quantize_money(m_share * amt / total_elig, decimals)
            allocated += share
            per_line_merch[idx] += share

    return per_line_merch, tot_disc, tot_plat, tot_agent, tot_merch
