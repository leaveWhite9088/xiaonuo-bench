# -*- coding: utf-8 -*-
"""三方联合营销活动预算池、单次核销优惠券绑定、下单原子扣减与取消退回服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from money import (
    ConflictError,
    NotFoundError,
    ONE,
    ValidationError,
    ZERO,
    fmt_amount,
    quantize_amount,
    to_decimal,
    to_optional_decimal,
    to_sortable_ts,
)
from rule_service import get_currency_decimals


def upsert_campaign(conn: sqlite3.Connection, payload: dict) -> dict:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    budget_cap = to_decimal(payload.get("budget_cap"), "budget_cap")
    platform_ratio = to_decimal(payload.get("platform_ratio"), "platform_ratio")
    agent_ratio = to_optional_decimal(payload.get("agent_ratio"), "agent_ratio", ZERO)
    merchant_ratio = to_decimal(payload.get("merchant_ratio"), "merchant_ratio")
    min_order_amount = to_optional_decimal(payload.get("min_order_amount"), "min_order_amount", ZERO)
    allowed_categories = payload.get("allowed_categories") or []
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    effective_to_raw = payload.get("effective_to")
    recorded_at_raw = str(payload.get("recorded_at") or effective_from_raw).strip()

    if not campaign_id or not country or not currency or not effective_from_raw:
        raise ValidationError("Missing required campaign fields")
    if budget_cap < ZERO or min_order_amount < ZERO:
        raise ValidationError("Negative campaign budget or min_order_amount")
    if platform_ratio < ZERO or agent_ratio < ZERO or merchant_ratio < ZERO:
        raise ValidationError("Negative campaign ratio")
    if platform_ratio + agent_ratio + merchant_ratio != ONE:
        raise ValidationError("platform_ratio + agent_ratio + merchant_ratio must equal 1")
    if not isinstance(allowed_categories, list):
        raise ValidationError("allowed_categories must be a list")

    decimals = get_currency_decimals(conn, currency)
    eff_from_ts = to_sortable_ts(effective_from_raw)
    eff_to_ts = to_sortable_ts(str(effective_to_raw)) if effective_to_raw else None
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT INTO campaigns (
            campaign_id, country, currency, budget_cap,
            platform_ratio, agent_ratio, merchant_ratio,
            min_order_amount, allowed_categories_json,
            effective_from, effective_from_raw, effective_to, effective_to_raw,
            recorded_at, recorded_at_raw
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
            effective_from_raw = excluded.effective_from_raw,
            effective_to = excluded.effective_to,
            effective_to_raw = excluded.effective_to_raw,
            recorded_at = excluded.recorded_at,
            recorded_at_raw = excluded.recorded_at_raw
        """,
        (
            campaign_id,
            country,
            currency,
            fmt_amount(budget_cap, decimals),
            str(platform_ratio),
            str(agent_ratio),
            str(merchant_ratio),
            fmt_amount(min_order_amount, decimals),
            json.dumps([str(c) for c in allowed_categories], ensure_ascii=False),
            eff_from_ts,
            effective_from_raw,
            eff_to_ts,
            str(effective_to_raw) if effective_to_raw else None,
            rec_ts,
            recorded_at_raw,
        ),
    )
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "budget_cap": fmt_amount(budget_cap, decimals),
    }


def _get_campaign_usage(conn: sqlite3.Connection, campaign_id: str, as_of_ts: str | None = None) -> tuple[Decimal, int]:
    params: list[str] = [campaign_id]
    as_of_clause = ""
    if as_of_ts:
        as_of_clause = "AND recorded_at <= ?"
        params.append(as_of_ts)
    rows = conn.execute(
        f"SELECT amount, delta_orders FROM campaign_budget_events WHERE campaign_id = ? {as_of_clause}",
        params,
    ).fetchall()
    used = sum((Decimal(r["amount"]) for r in rows), ZERO)
    orders_cnt = sum((int(r["delta_orders"]) for r in rows), 0)
    return used, max(0, orders_cnt)


def get_campaign_status(conn: sqlite3.Connection, campaign_id: str, as_of: str | None = None) -> dict:
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not row:
        raise NotFoundError(f"Campaign not found: {campaign_id}")
    as_of_ts = to_sortable_ts(as_of) if as_of else None
    if as_of_ts and row["recorded_at"] > as_of_ts:
        raise NotFoundError(f"Campaign not known as of {as_of}")

    decimals = get_currency_decimals(conn, row["currency"])
    cap = Decimal(row["budget_cap"])
    used, orders_cnt = _get_campaign_usage(conn, campaign_id, as_of_ts=as_of_ts)
    remaining = cap - used
    if remaining < ZERO:
        remaining = ZERO

    return {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_amount(cap, decimals),
        "budget_used": fmt_amount(used, decimals),
        "budget_remaining": fmt_amount(remaining, decimals),
        "orders_count": orders_cnt,
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict) -> dict:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    discount_amount = to_decimal(payload.get("discount_amount"), "discount_amount")
    user_id = payload.get("user_id")
    expires_at_raw = payload.get("expires_at")
    recorded_at_raw = str(payload.get("recorded_at") or "").strip()

    if not coupon_id or not campaign_id or not recorded_at_raw:
        raise ValidationError("Missing required coupon bind fields")
    if discount_amount <= ZERO:
        raise ValidationError("discount_amount must be positive")

    camp = conn.execute("SELECT campaign_id, currency FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not camp:
        raise NotFoundError(f"Campaign not found: {campaign_id}")

    existing = conn.execute(
        "SELECT coupon_id, campaign_id, status FROM coupons WHERE coupon_id = ?",
        (coupon_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "coupon_id": existing["coupon_id"],
            "campaign_id": existing["campaign_id"],
            "status": existing["status"],
        }

    decimals = get_currency_decimals(conn, camp["currency"])
    exp_ts = to_sortable_ts(str(expires_at_raw)) if expires_at_raw else None
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT INTO coupons (
            coupon_id, campaign_id, discount_amount, user_id,
            expires_at, expires_at_raw, recorded_at, status, used_order_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'ISSUED', NULL)
        """,
        (
            coupon_id,
            campaign_id,
            fmt_amount(discount_amount, decimals),
            str(user_id) if user_id is not None else None,
            exp_ts,
            str(expires_at_raw) if expires_at_raw else None,
            rec_ts,
        ),
    )
    return {
        "ok": True,
        "coupon_id": coupon_id,
        "campaign_id": campaign_id,
        "status": "ISSUED",
    }


def resolve_and_reserve_coupons(
    conn: sqlite3.Connection,
    order_id: str,
    raw_coupons: list[dict],
    lines: list[dict],
    fx_rate: Decimal,
    decimals: int,
    ordered_at_raw: str,
    recorded_at_raw: str,
) -> list[dict]:
    """在 BEGIN IMMEDIATE 事务内解析订单优惠券、校验有效期与单次核销，并原子扣减活动预算池。"""
    if not raw_coupons:
        return []

    ordered_ts = to_sortable_ts(ordered_at_raw)
    recorded_ts = to_sortable_ts(recorded_at_raw)

    order_items_total = sum(
        (to_decimal(ln.get("unit_price"), "unit_price") * to_decimal(ln.get("qty"), "qty") * fx_rate for ln in lines),
        ZERO,
    )

    resolved: list[dict] = []
    # 按活动汇总当单预算消耗，支持单笔订单内多张券关联同一活动时统一扣减不超支
    camp_burns: dict[str, Decimal] = {}

    for item in raw_coupons:
        if not isinstance(item, dict):
            raise ValidationError("Each coupon must be an object")

        coupon_id = str(item.get("coupon_id") or "").strip() or None
        campaign_id = str(item.get("campaign_id") or "").strip() or None
        is_prebound = False
        bound_row = None

        if coupon_id:
            bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
            if bound_row:
                is_prebound = True
                if bound_row["status"] != "ISSUED":
                    raise ConflictError(f"COUPON_ALREADY_USED:{coupon_id}")
                if bound_row["expires_at"] and ordered_ts > bound_row["expires_at"]:
                    raise ConflictError(f"COUPON_EXPIRED:{coupon_id}")
                campaign_id = bound_row["campaign_id"]

        camp_row = None
        if campaign_id:
            camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if camp_row:
                if ordered_ts < camp_row["effective_from"]:
                    raise ConflictError(f"CAMPAIGN_NOT_ACTIVE:{campaign_id}")
                if camp_row["effective_to"] and ordered_ts > camp_row["effective_to"]:
                    raise ConflictError(f"CAMPAIGN_EXPIRED:{campaign_id}")
                min_amt = Decimal(camp_row["min_order_amount"])
                if order_items_total < min_amt:
                    raise ConflictError(f"CAMPAIGN_MIN_ORDER_NOT_MET:{campaign_id}")

        if is_prebound and item.get("discount_amount") is None:
            disc_raw = Decimal(bound_row["discount_amount"])
        else:
            disc_raw = to_decimal(item.get("discount_amount"), "discount_amount")

        if disc_raw < ZERO:
            raise ValidationError("discount_amount cannot be negative")
        disc = quantize_amount(disc_raw * fx_rate, decimals)

        if camp_row and item.get("platform_ratio") is None and item.get("merchant_ratio") is None:
            p_ratio = Decimal(camp_row["platform_ratio"])
            a_ratio = Decimal(camp_row["agent_ratio"])
            m_ratio = Decimal(camp_row["merchant_ratio"])
        else:
            p_ratio = to_optional_decimal(item.get("platform_ratio"), "platform_ratio", ZERO)
            a_ratio = to_optional_decimal(item.get("agent_ratio"), "agent_ratio", ZERO)
            m_ratio = to_optional_decimal(item.get("merchant_ratio"), "merchant_ratio", ZERO)
            if p_ratio + a_ratio + m_ratio != ONE:
                raise ValidationError("Coupon ratios must sum to 1")

        if item.get("allowed_categories") is not None:
            allowed_cats = [str(c) for c in (item.get("allowed_categories") or [])]
        elif camp_row:
            allowed_cats = json.loads(camp_row["allowed_categories_json"] or "[]")
        else:
            allowed_cats = []

        merchant_share = quantize_amount(disc * m_ratio, decimals)
        agent_share = quantize_amount(disc * a_ratio, decimals)
        platform_share = disc - merchant_share - agent_share
        budget_burn = platform_share + agent_share

        if camp_row:
            camp_burns[campaign_id] = camp_burns.get(campaign_id, ZERO) + budget_burn

        resolved.append(
            {
                "coupon_id": coupon_id,
                "campaign_id": campaign_id,
                "is_prebound": is_prebound,
                "discount_amount": fmt_amount(disc, decimals),
                "platform_share": fmt_amount(platform_share, decimals),
                "agent_share": fmt_amount(agent_share, decimals),
                "merchant_share": fmt_amount(merchant_share, decimals),
                "budget_burn": fmt_amount(budget_burn, decimals),
                "allowed_categories": allowed_cats,
            }
        )

    # 校验并原子扣减每个涉及的活动预算池（绝不允许超支）
    for cid, burn in camp_burns.items():
        camp_row = conn.execute("SELECT budget_cap, currency FROM campaigns WHERE campaign_id = ?", (cid,)).fetchone()
        cap = Decimal(camp_row["budget_cap"])
        used, _ = _get_campaign_usage(conn, cid)
        if used + burn > cap:
            raise ConflictError(f"CAMPAIGN_BUDGET_EXCEEDED:{cid}")
        c_dec = get_currency_decimals(conn, camp_row["currency"])
        conn.execute(
            """
            INSERT INTO campaign_budget_events (
                campaign_id, order_id, event_type, amount, delta_orders, recorded_at
            ) VALUES (?, ?, 'RESERVE', ?, 1, ?)
            """,
            (cid, order_id, fmt_amount(burn, c_dec), recorded_ts),
        )

    # 标记预绑定优惠券为已核销
    for rc in resolved:
        if rc["is_prebound"] and rc["coupon_id"]:
            conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, rc["coupon_id"]),
            )

    return resolved


def release_order_coupons(
    conn: sqlite3.Connection,
    order_id: str,
    resolved_coupons: list[dict],
    recorded_at_raw: str,
) -> None:
    """订单在 BEFORE_ACCEPT 全额无责取消时，退回单次优惠券状态并释放活动预算。"""
    if not resolved_coupons:
        return
    rec_ts = to_sortable_ts(recorded_at_raw)

    # 退回预绑定优惠券
    for rc in resolved_coupons:
        if rc.get("is_prebound") and rc.get("coupon_id"):
            conn.execute(
                "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE coupon_id = ? AND used_order_id = ?",
                (rc["coupon_id"], order_id),
            )

    # 退回活动预算（幂等防重）
    reserved_rows = conn.execute(
        """
        SELECT campaign_id, amount FROM campaign_budget_events
        WHERE order_id = ? AND event_type = 'RESERVE'
        """,
        (order_id,),
    ).fetchall()
    for r in reserved_rows:
        cid = r["campaign_id"]
        amt = Decimal(r["amount"])
        camp_row = conn.execute("SELECT currency FROM campaigns WHERE campaign_id = ?", (cid,)).fetchone()
        c_dec = get_currency_decimals(conn, camp_row["currency"]) if camp_row else 2
        conn.execute(
            """
            INSERT OR IGNORE INTO campaign_budget_events (
                campaign_id, order_id, event_type, amount, delta_orders, recorded_at
            ) VALUES (?, ?, 'RELEASE', ?, -1, ?)
            """,
            (cid, order_id, fmt_amount(-amt, c_dec), rec_ts),
        )
