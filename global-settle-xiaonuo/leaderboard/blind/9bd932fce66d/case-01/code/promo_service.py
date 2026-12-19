# -*- coding: utf-8 -*-
"""三方联合营销活动预算池与单次核销优惠券管理服务模块（高并发防超支）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import DatabaseManager
from money import (
    ONE,
    ZERO,
    ConflictError,
    NotFoundError,
    ValidationError,
    canonical_ts,
    fmt_money,
    now_iso,
    quantize_money,
    to_decimal,
    to_non_negative_decimal,
    to_positive_decimal,
)
from pricing import split_coupon_shares
from rule_service import RuleService


class PromoService:
    def __init__(self, db: DatabaseManager, rule_service: RuleService) -> None:
        self.db = db
        self.rule_service = rule_service

    # -------------------- #13 创建或更新联合营销活动池 --------------------

    def upsert_campaign(self, payload: dict) -> tuple[int, dict]:
        campaign_id = (payload.get("campaign_id") or "").strip()
        country = (payload.get("country") or "").strip().upper()
        currency = (payload.get("currency") or "").strip().upper()
        if not campaign_id or not country or not currency:
            raise ValidationError("campaign_id, country, currency are required")

        budget_cap = to_non_negative_decimal(payload.get("budget_cap"), "budget_cap")
        p_ratio = to_non_negative_decimal(payload.get("platform_ratio", "0"), "platform_ratio")
        a_ratio = to_non_negative_decimal(payload.get("agent_ratio", "0"), "agent_ratio")
        m_ratio = to_non_negative_decimal(payload.get("merchant_ratio", "0"), "merchant_ratio")
        if p_ratio + a_ratio + m_ratio != ONE:
            raise ValidationError(
                f"Campaign ratios must sum to 1: {p_ratio} + {a_ratio} + {m_ratio} != 1"
            )

        min_order_amount = to_non_negative_decimal(payload.get("min_order_amount", "0"), "min_order_amount")
        allowed_cats = payload.get("allowed_categories") or []
        if not isinstance(allowed_cats, list):
            raise ValidationError("allowed_categories must be a list")
        allowed_cats = [str(c) for c in allowed_cats if c is not None]

        eff_from_raw = payload.get("effective_from") or now_iso()
        eff_from_ts = canonical_ts(eff_from_raw, "effective_from")
        eff_to_raw = payload.get("effective_to")
        eff_to_ts = canonical_ts(eff_to_raw, "effective_to") if eff_to_raw else None
        rec_raw = payload.get("recorded_at") or eff_from_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            decimals = self.rule_service.get_currency_decimals(conn, currency)
            cap_str = fmt_money(budget_cap, decimals)
            min_str = fmt_money(min_order_amount, decimals)

            conn.execute(
                """
                INSERT INTO campaigns(
                    campaign_id, country, currency, currency_decimals,
                    budget_cap, budget_used, orders_count,
                    platform_ratio, agent_ratio, merchant_ratio,
                    min_order_amount, allowed_categories_json,
                    effective_from, effective_from_raw, effective_to, effective_to_raw,
                    recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id) DO UPDATE SET
                    country = excluded.country,
                    currency = excluded.currency,
                    currency_decimals = excluded.currency_decimals,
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
                    decimals,
                    cap_str,
                    fmt_money(ZERO, decimals),
                    format(p_ratio, "f"),
                    format(a_ratio, "f"),
                    format(m_ratio, "f"),
                    min_str,
                    json.dumps(allowed_cats, ensure_ascii=False),
                    eff_from_ts,
                    eff_from_raw,
                    eff_to_ts,
                    eff_to_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "budget_cap": cap_str,
        }

    # -------------------- #14 查询营销活动预算状态 --------------------

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict]:
        campaign_id = (campaign_id or "").strip()
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if row is None:
                raise NotFoundError(f"Campaign not found: {campaign_id}")
            if as_of_ts is not None and row["recorded_at"] > as_of_ts:
                raise NotFoundError(f"Campaign {campaign_id} not yet recorded as_of {as_of_raw}")

            decimals = int(row["currency_decimals"])
            cap = to_decimal(row["budget_cap"])

            if as_of_ts is None:
                used = to_decimal(row["budget_used"])
                orders_count = int(row["orders_count"])
            else:
                evts = conn.execute(
                    """
                    SELECT delta, order_delta FROM campaign_budget_events
                    WHERE campaign_id = ? AND recorded_at <= ?
                    """,
                    (campaign_id, as_of_ts),
                ).fetchall()
                used = ZERO
                orders_count = 0
                for e in evts:
                    used += to_decimal(e["delta"])
                    orders_count += int(e["order_delta"])
                if used < ZERO:
                    used = ZERO
                if orders_count < 0:
                    orders_count = 0

            remaining = max(ZERO, cap - used)
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": row["currency"],
                "budget_cap": fmt_money(cap, decimals),
                "budget_used": fmt_money(used, decimals),
                "budget_remaining": fmt_money(remaining, decimals),
                "orders_count": orders_count,
            }

    # -------------------- #15 发放绑定单次优惠券 --------------------

    def bind_coupon(self, payload: dict) -> tuple[int, dict]:
        coupon_id = (payload.get("coupon_id") or "").strip()
        campaign_id = (payload.get("campaign_id") or "").strip()
        if not coupon_id or not campaign_id:
            raise ValidationError("coupon_id and campaign_id are required")

        discount_amount = to_positive_decimal(payload.get("discount_amount"), "discount_amount")
        user_id = str(payload.get("user_id") or "")
        exp_raw = payload.get("expires_at")
        exp_ts = canonical_ts(exp_raw, "expires_at") if exp_raw else None
        rec_raw = payload.get("recorded_at") or now_iso()
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            camp = conn.execute("SELECT currency_decimals FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
            if camp is None:
                raise NotFoundError(f"Campaign not found: {campaign_id}")
            decimals = int(camp["currency_decimals"])

            existing = conn.execute(
                "SELECT coupon_id, campaign_id, status FROM coupons WHERE coupon_id = ?",
                (coupon_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "coupon_id": existing["coupon_id"],
                    "campaign_id": existing["campaign_id"],
                    "status": existing["status"],
                }

            conn.execute(
                """
                INSERT INTO coupons(
                    coupon_id, campaign_id, discount_amount, user_id,
                    expires_at, expires_at_raw, status, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, 'ISSUED', ?, ?)
                """,
                (
                    coupon_id,
                    campaign_id,
                    fmt_money(discount_amount, decimals),
                    user_id,
                    exp_ts,
                    exp_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": campaign_id,
            "status": "ISSUED",
        }

    # -------------------- 事务内原子扣减与退还（防并发超支/重核销） --------------------

    def reserve_coupons_for_order_tx(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        raw_coupons: list[dict],
        orig_goods_total: Decimal,
        ordered_at_ts: str,
        recorded_at_ts: str,
        fx_rate: Decimal,
        fallback_decimals: int,
    ) -> list[dict]:
        """在 BEGIN IMMEDIATE 事务内原子校验并扣减优惠券与活动预算池，超支或重复核销一律抛 409。"""
        if not raw_coupons:
            return []

        resolved_list: list[dict] = []
        seen_coupon_ids: set[str] = set()
        counted_campaigns: set[str] = set()

        for item in raw_coupons:
            if not isinstance(item, dict):
                raise ValidationError("Each coupon entry must be an object")

            coupon_id = (item.get("coupon_id") or "").strip() or None
            if coupon_id:
                if coupon_id in seen_coupon_ids:
                    raise ConflictError(f"Duplicate coupon_id in same order: {coupon_id}")
                seen_coupon_ids.add(coupon_id)

            bound_row = None
            if coupon_id:
                bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()

            if bound_row is not None:
                if bound_row["status"] != "ISSUED":
                    raise ConflictError(f"Coupon {coupon_id} already redeemed (status={bound_row['status']})")
                if bound_row["expires_at"] and ordered_at_ts > bound_row["expires_at"]:
                    raise ConflictError(f"Coupon {coupon_id} expired at {bound_row['expires_at_raw']}")
                campaign_id = bound_row["campaign_id"]
                discount_amount = to_non_negative_decimal(bound_row["discount_amount"], "discount_amount")
            else:
                campaign_id = (item.get("campaign_id") or "").strip() or None
                if item.get("discount_amount") is None:
                    raise ValidationError(f"Unbound coupon {coupon_id or ''} requires discount_amount")
                discount_amount = to_non_negative_decimal(item.get("discount_amount"), "discount_amount")

            camp_row = None
            if campaign_id:
                camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
                if bound_row is not None and camp_row is None:
                    raise NotFoundError(f"Bound campaign not found: {campaign_id}")

            if camp_row is not None:
                # 校验活动有效期与最低下单门槛
                if ordered_at_ts < camp_row["effective_from"]:
                    raise ConflictError(f"Campaign {campaign_id} not yet active at {ordered_at_ts}")
                if camp_row["effective_to"] and ordered_at_ts > camp_row["effective_to"]:
                    raise ConflictError(f"Campaign {campaign_id} expired at {camp_row['effective_to_raw']}")

                min_amt = to_decimal(camp_row["min_order_amount"])
                if orig_goods_total * fx_rate < min_amt:
                    raise ConflictError(
                        f"Order amount {orig_goods_total * fx_rate} below campaign {campaign_id} min_order_amount {min_amt}"
                    )

                camp_decimals = int(camp_row["currency_decimals"])
                p_ratio = to_non_negative_decimal(
                    item.get("platform_ratio", camp_row["platform_ratio"]), "platform_ratio"
                )
                a_ratio = to_non_negative_decimal(
                    item.get("agent_ratio", camp_row["agent_ratio"]), "agent_ratio"
                )
                m_ratio = to_non_negative_decimal(
                    item.get("merchant_ratio", camp_row["merchant_ratio"]), "merchant_ratio"
                )
                if p_ratio + a_ratio + m_ratio != ONE:
                    raise ValidationError("Coupon ratios must sum to 1")

                camp_allowed = json.loads(camp_row["allowed_categories_json"] or "[]")
                allowed_cats = item.get("allowed_categories")
                if allowed_cats is None:
                    allowed_cats = camp_allowed

                # 平台 + 代理出资之和计入活动预算消耗（按结算币种精度量化）
                disc_settled = quantize_money(discount_amount * fx_rate, camp_decimals)
                p_share, a_share, _m_share = split_coupon_shares(disc_settled, p_ratio, a_ratio, m_ratio, camp_decimals)
                budget_need = quantize_money(p_share + a_share, camp_decimals)

                cap = to_decimal(camp_row["budget_cap"])
                used = to_decimal(camp_row["budget_used"])
                if used + budget_need > cap:
                    raise ConflictError(
                        f"Campaign {campaign_id} budget exceeded: used={used} + need={budget_need} > cap={cap}"
                    )

                new_used = quantize_money(used + budget_need, camp_decimals)
                ord_delta = 0 if campaign_id in counted_campaigns else 1
                counted_campaigns.add(campaign_id)

                conn.execute(
                    """
                    UPDATE campaigns
                    SET budget_used = ?, orders_count = orders_count + ?
                    WHERE campaign_id = ?
                    """,
                    (fmt_money(new_used, camp_decimals), ord_delta, campaign_id),
                )
                conn.execute(
                    """
                    INSERT INTO campaign_budget_events(
                        campaign_id, order_id, delta, order_delta, ref_type, recorded_at
                    ) VALUES (?, ?, ?, ?, 'ORDER_CREATE', ?)
                    """,
                    (campaign_id, order_id, fmt_money(budget_need, camp_decimals), ord_delta, recorded_at_ts),
                )
            else:
                camp_decimals = fallback_decimals
                p_ratio = to_non_negative_decimal(item.get("platform_ratio", "0"), "platform_ratio")
                a_ratio = to_non_negative_decimal(item.get("agent_ratio", "0"), "agent_ratio")
                if item.get("merchant_ratio") is not None:
                    m_ratio = to_non_negative_decimal(item.get("merchant_ratio"), "merchant_ratio")
                else:
                    m_ratio = ONE - p_ratio - a_ratio
                    if m_ratio < ZERO:
                        raise ValidationError("Coupon platform_ratio + agent_ratio exceeds 1")
                if p_ratio + a_ratio + m_ratio != ONE:
                    raise ValidationError("Coupon ratios must sum to 1")
                allowed_cats = item.get("allowed_categories") or []
                budget_need = ZERO

            if bound_row is not None:
                conn.execute(
                    """
                    UPDATE coupons SET status = 'USED', used_order_id = ?, used_at = ?
                    WHERE coupon_id = ?
                    """,
                    (order_id, recorded_at_ts, coupon_id),
                )

            resolved_list.append(
                {
                    "coupon_id": coupon_id,
                    "bound": bound_row is not None,
                    "campaign_id": campaign_id,
                    "campaign_tracked": camp_row is not None,
                    "discount_amount": format(discount_amount, "f"),
                    "platform_ratio": format(p_ratio, "f"),
                    "agent_ratio": format(a_ratio, "f"),
                    "merchant_ratio": format(m_ratio, "f"),
                    "allowed_categories": [str(c) for c in (allowed_cats or [])],
                    "budget_reserved": fmt_money(budget_need, camp_decimals),
                    "camp_decimals": camp_decimals,
                }
            )

        return resolved_list

    def release_coupons_for_cancel_tx(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        resolved_coupons: list[dict],
        recorded_at_ts: str,
    ) -> None:
        """订单在 BEFORE_ACCEPT 等全额无责取消时退回预绑定券并归还活动预算池。"""
        if not resolved_coupons:
            return
        released_campaigns: set[str] = set()
        for cpn in resolved_coupons:
            if cpn.get("bound") and cpn.get("coupon_id"):
                conn.execute(
                    """
                    UPDATE coupons
                    SET status = 'ISSUED', used_order_id = NULL, used_at = NULL
                    WHERE coupon_id = ? AND used_order_id = ?
                    """,
                    (cpn["coupon_id"], order_id),
                )
            if cpn.get("campaign_tracked") and cpn.get("campaign_id"):
                cid = cpn["campaign_id"]
                reserved = to_decimal(cpn.get("budget_reserved", "0"))
                camp = conn.execute(
                    "SELECT budget_used, orders_count, currency_decimals FROM campaigns WHERE campaign_id = ?",
                    (cid,),
                ).fetchone()
                if camp is not None:
                    dec = int(camp["currency_decimals"])
                    new_used = max(ZERO, quantize_money(to_decimal(camp["budget_used"]) - reserved, dec))
                    ord_delta = 0 if cid in released_campaigns else -1
                    released_campaigns.add(cid)
                    new_cnt = max(0, int(camp["orders_count"]) + ord_delta)
                    conn.execute(
                        "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
                        (fmt_money(new_used, dec), new_cnt, cid),
                    )
                    conn.execute(
                        """
                        INSERT INTO campaign_budget_events(
                            campaign_id, order_id, delta, order_delta, ref_type, recorded_at
                        ) VALUES (?, ?, ?, ?, 'ORDER_CANCEL_RELEASE', ?)
                        """,
                        (cid, order_id, fmt_money(-reserved, dec), ord_delta, recorded_at_ts),
                    )
