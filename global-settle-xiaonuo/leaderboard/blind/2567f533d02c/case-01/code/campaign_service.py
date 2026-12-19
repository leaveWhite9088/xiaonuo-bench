# -*- coding: utf-8 -*-
"""三方联合营销活动预算池与单次核销优惠券服务（#13–#15）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from decimal_utils import ZERO, ValidationError, fmt_money, iso_key, parse_decimal, quantize_money
from rule_service import get_currency_decimals


class ConflictError(RuntimeError):
    """业务冲突错误（映射为 HTTP 409）。"""


def upsert_campaign(db_manager, payload: dict) -> tuple[int, dict]:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    effective_from = payload.get("effective_from")
    effective_to = payload.get("effective_to")
    recorded_at = payload.get("recorded_at") or effective_from

    if not campaign_id or not country or not currency:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}

    try:
        budget_cap = parse_decimal(payload.get("budget_cap"), "budget_cap", allow_negative=False)
        p_ratio = parse_decimal(payload.get("platform_ratio", "0"), "platform_ratio", allow_negative=False)
        a_ratio = parse_decimal(payload.get("agent_ratio", "0"), "agent_ratio", allow_negative=False)
        m_ratio = parse_decimal(payload.get("merchant_ratio", "0"), "merchant_ratio", allow_negative=False)
        if p_ratio + a_ratio + m_ratio != Decimal("1"):
            return 400, {"ok": False, "error": "CAMPAIGN_RATIOS_MUST_SUM_TO_1"}
        min_order = parse_decimal(payload.get("min_order_amount", "0"), "min_order_amount", allow_negative=False)
        raw_cats = payload.get("allowed_categories")
        allowed_cats = (
            [str(c).strip().upper() for c in raw_cats if str(c).strip()]
            if raw_cats is not None
            else None
        )
        eff_from_key = iso_key(effective_from, "effective_from")
        eff_to_key = iso_key(effective_to, "effective_to") if effective_to not in (None, "") else None
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        decimals = get_currency_decimals(conn, currency)
        cap_str = fmt_money(budget_cap, decimals)
        existing = conn.execute(
            "SELECT budget_used FROM campaigns WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE campaigns
                SET country = ?, currency = ?, budget_cap = ?,
                    platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                    min_order_amount = ?, allowed_categories_json = ?,
                    effective_from = ?, effective_from_key = ?,
                    effective_to = ?, effective_to_key = ?,
                    recorded_at = ?, recorded_at_key = ?
                WHERE campaign_id = ?
                """,
                (
                    country,
                    currency,
                    cap_str,
                    format(p_ratio, "f"),
                    format(a_ratio, "f"),
                    format(m_ratio, "f"),
                    format(min_order, "f"),
                    json.dumps(allowed_cats, ensure_ascii=False) if allowed_cats is not None else None,
                    str(effective_from),
                    eff_from_key,
                    str(effective_to) if effective_to not in (None, "") else None,
                    eff_to_key,
                    str(recorded_at),
                    rec_key,
                    campaign_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO campaigns(
                    campaign_id, country, currency, budget_cap,
                    platform_ratio, agent_ratio, merchant_ratio,
                    min_order_amount, allowed_categories_json,
                    effective_from, effective_from_key, effective_to, effective_to_key,
                    recorded_at, recorded_at_key, budget_used, orders_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    campaign_id,
                    country,
                    currency,
                    cap_str,
                    format(p_ratio, "f"),
                    format(a_ratio, "f"),
                    format(m_ratio, "f"),
                    format(min_order, "f"),
                    json.dumps(allowed_cats, ensure_ascii=False) if allowed_cats is not None else None,
                    str(effective_from),
                    eff_from_key,
                    str(effective_to) if effective_to not in (None, "") else None,
                    eff_to_key,
                    str(recorded_at),
                    rec_key,
                    fmt_money(ZERO, decimals),
                ),
            )

    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": cap_str}


def get_campaign(db_manager, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if not camp:
            return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
        if as_of_key is not None and camp["recorded_at_key"] > as_of_key:
            return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

        decimals = get_currency_decimals(conn, camp["currency"])
        cap = Decimal(camp["budget_cap"])
        if as_of_key is not None:
            rows = conn.execute(
                "SELECT subsidy_amount, order_delta FROM campaign_usages WHERE campaign_id = ? AND recorded_at_key <= ?",
                (campaign_id, as_of_key),
            ).fetchall()
            used = sum((Decimal(r["subsidy_amount"]) for r in rows), ZERO)
            orders_cnt = sum((int(r["order_delta"]) for r in rows), 0)
        else:
            used = Decimal(camp["budget_used"])
            orders_cnt = int(camp["orders_count"])

        remaining = cap - used
        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "currency": camp["currency"],
            "budget_cap": fmt_money(cap, decimals),
            "budget_used": fmt_money(used, decimals),
            "budget_remaining": fmt_money(remaining, decimals),
            "orders_count": orders_cnt,
        }


def bind_coupon(db_manager, payload: dict) -> tuple[int, dict]:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    user_id = str(payload.get("user_id") or "").strip() or None
    expires_at = payload.get("expires_at")
    recorded_at = payload.get("recorded_at")
    if not coupon_id or not campaign_id:
        return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}

    try:
        discount_amount = parse_decimal(payload.get("discount_amount"), "discount_amount", allow_negative=False)
        exp_key = iso_key(expires_at, "expires_at") if expires_at not in (None, "") else None
        rec_key = iso_key(recorded_at, "recorded_at") if recorded_at else iso_key("2026-01-01T00:00:00Z")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        camp = conn.execute("SELECT campaign_id FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if not camp:
            return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
        existing = conn.execute("SELECT campaign_id, status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "coupon_id": coupon_id,
                "campaign_id": existing["campaign_id"],
                "status": existing["status"],
            }
        conn.execute(
            """
            INSERT INTO coupons(
                coupon_id, campaign_id, discount_amount, user_id, status,
                used_order_id, expires_at, expires_at_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, 'ISSUED', NULL, ?, ?, ?, ?)
            """,
            (
                coupon_id,
                campaign_id,
                format(discount_amount, "f"),
                user_id,
                str(expires_at) if expires_at not in (None, "") else None,
                exp_key,
                str(recorded_at or "2026-01-01T00:00:00Z"),
                rec_key,
            ),
        )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def reserve_coupons_for_order(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    raw_coupons: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    ord_key: str,
    rec_key: str,
    decimals: int,
    fx_rate: Decimal,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """在写事务内原子校验优惠券、锁死单次核销并扣减活动预算池。

    返回: (normalized_coupons_for_calc, applied_coupons_for_rollback)
    """
    if not raw_coupons:
        return [], []

    goods_gross_order = sum(
        (quantize_money(Decimal(ln["unit_price"]) * Decimal(ln["qty"]) * fx_rate, decimals) for ln in lines),
        ZERO,
    )
    normalized: list[dict[str, Any]] = []
    applied_records: list[dict[str, Any]] = []
    campaign_seen_in_order: set[str] = set()
    seen_coupon_ids: set[str] = set()

    for idx, c in enumerate(raw_coupons):
        if not isinstance(c, dict):
            raise ValidationError(f"coupons[{idx}] must be an object")
        coupon_id = str(c.get("coupon_id") or "").strip() or None
        is_bound = False
        campaign_id = str(c.get("campaign_id") or "").strip() or None
        disc_raw = c.get("discount_amount")
        p_ratio_raw = c.get("platform_ratio")
        a_ratio_raw = c.get("agent_ratio")
        m_ratio_raw = c.get("merchant_ratio")
        allowed_cats = c.get("allowed_categories")

        if coupon_id:
            if coupon_id in seen_coupon_ids:
                raise ConflictError(f"DUPLICATE_COUPON_IN_ORDER: {coupon_id}")
            seen_coupon_ids.add(coupon_id)
            bound = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
            if bound is not None:
                is_bound = True
                if bound["status"] != "ISSUED":
                    raise ConflictError(f"COUPON_ALREADY_USED: {coupon_id}")
                if bound["expires_at_key"] and ord_key > bound["expires_at_key"]:
                    raise ConflictError(f"COUPON_EXPIRED: {coupon_id}")
                campaign_id = bound["campaign_id"]
                if disc_raw is None:
                    disc_raw = bound["discount_amount"]

        camp = None
        if campaign_id:
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if camp is not None:
                if camp["effective_from_key"] > ord_key or (camp["effective_to_key"] and ord_key > camp["effective_to_key"]):
                    raise ConflictError(f"CAMPAIGN_NOT_ACTIVE: {campaign_id}")
                min_amt = Decimal(camp["min_order_amount"]) * fx_rate
                if goods_gross_order < min_amt:
                    raise ConflictError(f"ORDER_BELOW_CAMPAIGN_MIN: {campaign_id}")
                if p_ratio_raw is None:
                    p_ratio_raw = camp["platform_ratio"]
                if a_ratio_raw is None:
                    a_ratio_raw = camp["agent_ratio"]
                if m_ratio_raw is None:
                    m_ratio_raw = camp["merchant_ratio"]
                if allowed_cats is None and camp["allowed_categories_json"] is not None:
                    allowed_cats = json.loads(camp["allowed_categories_json"])
            elif is_bound:
                raise ConflictError(f"CAMPAIGN_NOT_FOUND: {campaign_id}")

        disc_amt = parse_decimal(disc_raw, f"coupons[{idx}].discount_amount", allow_negative=False)
        disc_settle = quantize_money(disc_amt * fx_rate, decimals)
        p_ratio = parse_decimal(p_ratio_raw if p_ratio_raw is not None else "0", f"coupons[{idx}].platform_ratio", allow_negative=False)
        a_ratio = parse_decimal(a_ratio_raw if a_ratio_raw is not None else "0", f"coupons[{idx}].agent_ratio", allow_negative=False)
        m_ratio = parse_decimal(m_ratio_raw if m_ratio_raw is not None else "0", f"coupons[{idx}].merchant_ratio", allow_negative=False)
        if p_ratio + a_ratio + m_ratio != Decimal("1"):
            raise ValidationError(f"coupons[{idx}] funding ratios must sum to 1")

        norm_cats = (
            [str(cat).strip().upper() for cat in allowed_cats if str(cat).strip()]
            if allowed_cats is not None and len(allowed_cats) > 0
            else None
        )
        if norm_cats is not None:
            eligible_any = any(ln["category"] in norm_cats and Decimal(ln["unit_price"]) > ZERO for ln in lines)
            if not eligible_any:
                raise ConflictError(f"COUPON_CATEGORY_MISMATCH: {coupon_id or campaign_id or idx}")

        # 按出资比例拆出商家、代理、平台（平台吃掉尾差，保证 p + a + m == disc）
        m_share = quantize_money(disc_settle * m_ratio, decimals)
        a_share = quantize_money(disc_settle * a_ratio, decimals)
        p_share = disc_settle - m_share - a_share
        subsidy = p_share + a_share

        if camp is not None:
            cap = Decimal(camp["budget_cap"])
            used = Decimal(camp["budget_used"])
            if used + subsidy > cap:
                raise ConflictError(f"CAMPAIGN_BUDGET_EXCEEDED: {campaign_id}")
            new_used = used + subsidy
            order_inc = 0 if campaign_id in campaign_seen_in_order else 1
            campaign_seen_in_order.add(campaign_id)
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + ? WHERE campaign_id = ?",
                (fmt_money(new_used, decimals), order_inc, campaign_id),
            )
            conn.execute(
                """
                INSERT INTO campaign_usages(campaign_id, order_id, coupon_id, subsidy_amount, order_delta, recorded_at_key)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (campaign_id, order_id, coupon_id, fmt_money(subsidy, decimals), order_inc, rec_key),
            )
            applied_records.append(
                {
                    "campaign_id": campaign_id,
                    "coupon_id": coupon_id if is_bound else None,
                    "subsidy_amount": fmt_money(subsidy, decimals),
                    "order_delta": order_inc,
                    "decimals": decimals,
                }
            )
        elif is_bound:
            applied_records.append(
                {
                    "campaign_id": None,
                    "coupon_id": coupon_id,
                    "subsidy_amount": "0",
                    "order_delta": 0,
                    "decimals": decimals,
                }
            )

        if is_bound:
            cur = conn.execute(
                "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ? AND status = 'ISSUED'",
                (order_id, coupon_id),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"COUPON_ALREADY_USED: {coupon_id}")

        normalized.append(
            {
                "coupon_id": coupon_id,
                "campaign_id": campaign_id,
                "discount_amount": format(disc_amt, "f"),
                "platform_ratio": format(p_ratio, "f"),
                "agent_ratio": format(a_ratio, "f"),
                "merchant_ratio": format(m_ratio, "f"),
                "allowed_categories": norm_cats,
            }
        )

    return normalized, applied_records


def restore_coupons_for_order(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    applied_coupons_json: str,
    rec_key: str,
) -> None:
    """订单在接单前或全额无责取消时，原子退回绑定优惠券并释放营销活动预算。"""
    applied = json.loads(applied_coupons_json or "[]")
    if not applied:
        return
    for item in applied:
        coupon_id = item.get("coupon_id")
        if coupon_id:
            conn.execute(
                "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE coupon_id = ? AND used_order_id = ?",
                (coupon_id, order_id),
            )
        campaign_id = item.get("campaign_id")
        if campaign_id:
            decimals = int(item.get("decimals", 2))
            subsidy = Decimal(item.get("subsidy_amount", "0"))
            order_delta = int(item.get("order_delta", 0))
            camp = conn.execute("SELECT budget_used, orders_count FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if camp:
                new_used = max(ZERO, Decimal(camp["budget_used"]) - subsidy)
                new_cnt = max(0, int(camp["orders_count"]) - order_delta)
                conn.execute(
                    "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
                    (fmt_money(new_used, decimals), new_cnt, campaign_id),
                )
            conn.execute(
                """
                INSERT INTO campaign_usages(campaign_id, order_id, coupon_id, subsidy_amount, order_delta, recorded_at_key)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (campaign_id, order_id, coupon_id, fmt_money(-subsidy, decimals), -order_delta, rec_key),
            )
