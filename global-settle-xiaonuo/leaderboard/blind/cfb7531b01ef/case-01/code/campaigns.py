# -*- coding: utf-8 -*-
"""联合营销活动预算池、单次核销优惠券绑定、防超支并发扣减与无责取消回退模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from money import ONE, ZERO, fmt_money, norm_ts, quantize, to_decimal
from rules import get_currency_decimals


def upsert_campaign(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    campaign_id = (payload.get("campaign_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    currency = (payload.get("currency") or "").strip().upper()
    if not campaign_id or not country or not currency:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_PAYLOAD"}

    decimals = get_currency_decimals(conn, currency)
    try:
        budget_cap = to_decimal(payload.get("budget_cap"), field_name="budget_cap")
        p_ratio = to_decimal(payload.get("platform_ratio", "0"), field_name="platform_ratio")
        a_ratio = to_decimal(payload.get("agent_ratio", "0"), field_name="agent_ratio")
        m_ratio = to_decimal(payload.get("merchant_ratio", "0"), field_name="merchant_ratio")
        min_order = to_decimal(payload.get("min_order_amount", "0"), field_name="min_order_amount")
        assert budget_cap is not None and p_ratio is not None and a_ratio is not None and m_ratio is not None and min_order is not None
        if budget_cap < ZERO or min_order < ZERO:
            raise ValueError("budget_cap and min_order_amount must be non-negative")
        if p_ratio < ZERO or a_ratio < ZERO or m_ratio < ZERO:
            raise ValueError("ratios must be non-negative")
        if p_ratio + a_ratio + m_ratio != ONE:
            raise ValueError("platform_ratio + agent_ratio + merchant_ratio must equal 1")

        allowed_cats = payload.get("allowed_categories") or []
        if not isinstance(allowed_cats, list):
            raise ValueError("allowed_categories must be a list")
        allowed_cats_clean = [str(c) for c in allowed_cats if str(c).strip()]

        effective_from = norm_ts(payload.get("effective_from"))
        effective_to = norm_ts(payload.get("effective_to")) if payload.get("effective_to") else None
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("effective_from"))
        assert effective_from is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_CAMPAIGN_VALUES", "detail": str(exc)}

    cap_str = fmt_money(budget_cap, decimals)
    conn.execute(
        """
        INSERT INTO campaigns(
            campaign_id, country, currency, currency_decimals,
            budget_cap, budget_used, orders_count,
            platform_ratio, agent_ratio, merchant_ratio,
            min_order_amount, allowed_categories_json,
            effective_from, effective_to, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(campaign_id) DO UPDATE SET
            country=excluded.country,
            currency=excluded.currency,
            currency_decimals=excluded.currency_decimals,
            budget_cap=excluded.budget_cap,
            platform_ratio=excluded.platform_ratio,
            agent_ratio=excluded.agent_ratio,
            merchant_ratio=excluded.merchant_ratio,
            min_order_amount=excluded.min_order_amount,
            allowed_categories_json=excluded.allowed_categories_json,
            effective_from=excluded.effective_from,
            effective_to=excluded.effective_to,
            recorded_at=excluded.recorded_at
        """,
        (
            campaign_id,
            country,
            currency,
            decimals,
            cap_str,
            fmt_money(ZERO, decimals),
            str(p_ratio),
            str(a_ratio),
            str(m_ratio),
            fmt_money(min_order, decimals),
            json.dumps(allowed_cats_clean, ensure_ascii=False),
            effective_from,
            effective_to,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": cap_str}


def get_campaign(
    conn: sqlite3.Connection,
    campaign_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if row is None or (as_of is not None and row["recorded_at"] > as_of):
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    decimals = int(row["currency_decimals"])
    cap = Decimal(row["budget_cap"])
    if as_of is None:
        used = Decimal(row["budget_used"])
        orders_cnt = int(row["orders_count"])
    else:
        evs = conn.execute(
            """
            SELECT budget_delta, order_count_delta
            FROM campaign_budget_events
            WHERE campaign_id = ? AND recorded_at <= ?
            """,
            (campaign_id, as_of),
        ).fetchall()
        used = sum((Decimal(e["budget_delta"]) for e in evs), ZERO)
        orders_cnt = sum((int(e["order_count_delta"]) for e in evs), 0)

    remaining = max(ZERO, cap - used)
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_money(cap, decimals),
        "budget_used": fmt_money(used, decimals),
        "budget_remaining": fmt_money(remaining, decimals),
        "orders_count": orders_cnt,
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    coupon_id = (payload.get("coupon_id") or "").strip()
    campaign_id = (payload.get("campaign_id") or "").strip()
    if not coupon_id or not campaign_id:
        return 400, {"ok": False, "error": "INVALID_COUPON_PAYLOAD"}

    camp = conn.execute("SELECT currency_decimals FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None:
        return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}

    existing = conn.execute("SELECT campaign_id, status FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": existing["campaign_id"],
            "status": existing["status"],
        }

    decimals = int(camp["currency_decimals"])
    try:
        discount = to_decimal(payload.get("discount_amount"), field_name="discount_amount")
        assert discount is not None and discount > ZERO
        expires_at = norm_ts(payload.get("expires_at")) if payload.get("expires_at") else None
        recorded_at = norm_ts(payload.get("recorded_at")) if payload.get("recorded_at") else "2026-01-01T00:00:00Z"
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_COUPON_VALUES", "detail": str(exc)}

    conn.execute(
        """
        INSERT INTO coupons(coupon_id, campaign_id, discount_amount, user_id, expires_at, status, used_order_id, recorded_at)
        VALUES (?, ?, ?, ?, ?, 'ISSUED', NULL, ?)
        """,
        (
            coupon_id,
            campaign_id,
            fmt_money(discount, decimals),
            str(payload.get("user_id") or ""),
            expires_at,
            recorded_at,
        ),
    )
    return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def reserve_coupons_for_order(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    coupons_raw: list[dict[str, Any]],
    lines: list[dict[str, Any]],
    order_currency: str,
    fx_rate: Decimal,
    ordered_at: str,
    recorded_at: str,
) -> tuple[list[dict[str, Any]] | None, tuple[int, dict[str, Any]] | None]:
    """在下单原子事务内校验、核销单次券并扣减活动预算池（防并发超支）。"""
    if not coupons_raw:
        return [], None

    order_subtotal_orig = sum(
        (Decimal(l["unit_price"]) * Decimal(l["qty"]) for l in lines),
        ZERO,
    )

    resolved: list[dict[str, Any]] = []
    camp_pending_spend: dict[str, Decimal] = {}
    camp_rows: dict[str, sqlite3.Row] = {}
    bound_coupon_ids_to_mark: list[str] = []
    seen_bound_ids: set[str] = set()

    for idx, item in enumerate(coupons_raw):
        if not isinstance(item, dict):
            return None, (400, {"ok": False, "error": "INVALID_COUPON_ITEM"})
        cid = (item.get("coupon_id") or "").strip() or None
        camp_id = (item.get("campaign_id") or "").strip() or None

        bound_row = None
        if cid:
            if cid in seen_bound_ids:
                return None, (409, {"ok": False, "error": "DUPLICATE_COUPON_IN_ORDER", "coupon_id": cid})
            bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (cid,)).fetchone()

        if bound_row is not None:
            if bound_row["status"] != "ISSUED":
                return None, (409, {"ok": False, "error": "COUPON_ALREADY_USED", "coupon_id": cid})
            if bound_row["expires_at"] and ordered_at > bound_row["expires_at"]:
                return None, (409, {"ok": False, "error": "COUPON_EXPIRED", "coupon_id": cid})
            camp_id = bound_row["campaign_id"]
            discount_orig = Decimal(bound_row["discount_amount"])
            seen_bound_ids.add(cid)
            bound_coupon_ids_to_mark.append(cid)
        else:
            try:
                d_val = to_decimal(item.get("discount_amount"), field_name=f"coupons[{idx}].discount_amount")
                assert d_val is not None and d_val > ZERO
                discount_orig = d_val
            except (ValueError, AssertionError, TypeError) as exc:
                return None, (400, {"ok": False, "error": "INVALID_COUPON_DISCOUNT", "detail": str(exc)})

        camp_row = None
        if camp_id:
            if camp_id not in camp_rows:
                camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
                if camp_row is None:
                    return None, (404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": camp_id})
                camp_rows[camp_id] = camp_row
            else:
                camp_row = camp_rows[camp_id]

            if ordered_at < camp_row["effective_from"] or (
                camp_row["effective_to"] and ordered_at > camp_row["effective_to"]
            ):
                return None, (409, {"ok": False, "error": "CAMPAIGN_NOT_ACTIVE", "campaign_id": camp_id})

            # 校验门槛金额（按活动币种换算）
            camp_decimals = int(camp_row["currency_decimals"])
            camp_fx = ONE if order_currency == camp_row["currency"] else fx_rate
            subtotal_in_camp = quantize(order_subtotal_orig * camp_fx, camp_decimals)
            if subtotal_in_camp < Decimal(camp_row["min_order_amount"]):
                return None, (409, {"ok": False, "error": "MIN_ORDER_AMOUNT_NOT_MET", "campaign_id": camp_id})

            p_ratio = to_decimal(item.get("platform_ratio"), allow_none=True)
            a_ratio = to_decimal(item.get("agent_ratio"), allow_none=True)
            m_ratio = to_decimal(item.get("merchant_ratio"), allow_none=True)
            if p_ratio is None and a_ratio is None and m_ratio is None:
                p_ratio = Decimal(camp_row["platform_ratio"])
                a_ratio = Decimal(camp_row["agent_ratio"])
                m_ratio = Decimal(camp_row["merchant_ratio"])
            else:
                p_ratio = p_ratio if p_ratio is not None else Decimal(camp_row["platform_ratio"])
                a_ratio = a_ratio if a_ratio is not None else Decimal(camp_row["agent_ratio"])
                m_ratio = m_ratio if m_ratio is not None else Decimal(camp_row["merchant_ratio"])

            allowed_cats = item.get("allowed_categories")
            if allowed_cats is None:
                allowed_cats = json.loads(camp_row["allowed_categories_json"] or "[]")
        else:
            try:
                p_ratio = to_decimal(item.get("platform_ratio", "0"), field_name="platform_ratio")
                a_ratio = to_decimal(item.get("agent_ratio", "0"), field_name="agent_ratio")
                m_ratio = to_decimal(item.get("merchant_ratio", "0"), field_name="merchant_ratio")
                assert p_ratio is not None and a_ratio is not None and m_ratio is not None
            except (ValueError, AssertionError, TypeError) as exc:
                return None, (400, {"ok": False, "error": "INVALID_COUPON_RATIOS", "detail": str(exc)})
            allowed_cats = item.get("allowed_categories") or []

        if p_ratio < ZERO or a_ratio < ZERO or m_ratio < ZERO or (p_ratio + a_ratio + m_ratio) != ONE:
            return None, (400, {"ok": False, "error": "COUPON_RATIOS_MUST_SUM_TO_ONE"})

        # 若有活动预算池，计算并预校验预算余额（平台 + 代理承担部分计入预算消耗）
        if camp_row is not None and camp_id is not None:
            camp_decimals = int(camp_row["currency_decimals"])
            camp_fx = ONE if order_currency == camp_row["currency"] else fx_rate
            disc_in_camp = quantize(discount_orig * camp_fx, camp_decimals)
            p_cost = quantize(disc_in_camp * p_ratio, camp_decimals)
            a_cost = quantize(disc_in_camp * a_ratio, camp_decimals)
            budget_cost = p_cost + a_cost
            cap = Decimal(camp_row["budget_cap"])
            already_used = Decimal(camp_row["budget_used"]) + camp_pending_spend.get(camp_id, ZERO)
            if already_used + budget_cost > cap:
                return None, (
                    409,
                    {
                        "ok": False,
                        "error": "CAMPAIGN_BUDGET_EXCEEDED",
                        "campaign_id": camp_id,
                    },
                )
            camp_pending_spend[camp_id] = camp_pending_spend.get(camp_id, ZERO) + budget_cost

        resolved.append({
            "coupon_id": cid,
            "campaign_id": camp_id,
            "discount_amount": str(discount_orig),
            "platform_ratio": str(p_ratio),
            "agent_ratio": str(a_ratio),
            "merchant_ratio": str(m_ratio),
            "allowed_categories": [str(c) for c in (allowed_cats or [])],
        })

    # 全部校验通过后再执行落库扣减与核销，确保单次失败不留脏状态
    for cid in bound_coupon_ids_to_mark:
        conn.execute(
            "UPDATE coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
            (order_id, cid),
        )

    for camp_id, spend in camp_pending_spend.items():
        camp_row = camp_rows[camp_id]
        camp_decimals = int(camp_row["currency_decimals"])
        new_used = Decimal(camp_row["budget_used"]) + spend
        new_cnt = int(camp_row["orders_count"]) + 1
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
            (fmt_money(new_used, camp_decimals), new_cnt, camp_id),
        )
        conn.execute(
            """
            INSERT INTO campaign_budget_events(campaign_id, order_id, budget_delta, order_count_delta, recorded_at)
            VALUES (?, ?, ?, 1, ?)
            """,
            (camp_id, order_id, fmt_money(spend, camp_decimals), recorded_at),
        )

    return resolved, None


def release_coupons_for_order(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    recorded_at: str,
) -> None:
    """订单在 BEFORE_ACCEPT 无责全额取消时，退回预绑定券并归还活动池预算。"""
    conn.execute(
        "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL WHERE used_order_id = ?",
        (order_id,),
    )
    evs = conn.execute(
        """
        SELECT campaign_id, budget_delta, order_count_delta
        FROM campaign_budget_events
        WHERE order_id = ?
        """,
        (order_id,),
    ).fetchall()
    net_by_camp: dict[str, tuple[Decimal, int]] = {}
    for e in evs:
        cid = e["campaign_id"]
        b, c = net_by_camp.get(cid, (ZERO, 0))
        net_by_camp[cid] = (b + Decimal(e["budget_delta"]), c + int(e["order_count_delta"]))

    for cid, (net_b, net_c) in net_by_camp.items():
        if net_b <= ZERO and net_c <= 0:
            continue
        camp = conn.execute(
            "SELECT currency_decimals, budget_used, orders_count FROM campaigns WHERE campaign_id = ?",
            (cid,),
        ).fetchone()
        if camp is None:
            continue
        dec = int(camp["currency_decimals"])
        new_used = max(ZERO, Decimal(camp["budget_used"]) - net_b)
        new_cnt = max(0, int(camp["orders_count"]) - net_c)
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
            (fmt_money(new_used, dec), new_cnt, cid),
        )
        conn.execute(
            """
            INSERT INTO campaign_budget_events(campaign_id, order_id, budget_delta, order_count_delta, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cid, order_id, fmt_money(-net_b, dec), -net_c, recorded_at),
        )
