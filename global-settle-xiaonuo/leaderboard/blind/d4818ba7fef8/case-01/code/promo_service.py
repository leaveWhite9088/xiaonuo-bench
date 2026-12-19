# -*- coding: utf-8 -*-
"""联合营销活动预算池、单次优惠券核销/退回与商家/门店专属协议覆盖服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from db import DatabaseManager
from money import (
    MAX_TS_US,
    ONE,
    ValidationError,
    ZERO,
    fmt_dec,
    fmt_money,
    json_dumps,
    now_utc,
    parse_iso,
    q,
    to_dec,
    to_int,
)
from rule_service import resolve_currency_decimals


class PromoConflictError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


class PromoNotFoundError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "promo_amount")


def resolve_effective_contract(
    conn,
    store_id: str | None,
    merchant_id: str | None,
    at_us: int,
    as_of_us: int | None = None,
) -> dict[str, Any] | None:
    """按 门店协议 > 商家协议 优先级查询有效专属协议。"""
    rec = MAX_TS_US if as_of_us is None else as_of_us
    candidates: list[tuple[str, str]] = []
    if store_id:
        candidates.append((store_id, "STORE"))
    if merchant_id:
        candidates.append((merchant_id, "MERCHANT"))

    for tid, ttype in candidates:
        row = conn.execute(
            """
            SELECT contract_id, target_id, target_type, commission_tiers_json, settlement_delay_days
            FROM contracts
            WHERE target_id=? AND target_type=?
              AND effective_from_us <= ?
              AND (effective_to_us IS NULL OR effective_to_us > ?)
              AND recorded_at_us <= ?
            ORDER BY recorded_at_us DESC, effective_from_us DESC, seq DESC
            LIMIT 1
            """,
            (tid, ttype, at_us, at_us, rec),
        ).fetchone()
        if row is not None:
            return {
                "contract_id": str(row["contract_id"]),
                "target_id": str(row["target_id"]),
                "target_type": str(row["target_type"]),
                "commission_tiers": json.loads(row["commission_tiers_json"]),
                "settlement_delay_days": None if row["settlement_delay_days"] is None else int(row["settlement_delay_days"]),
            }
    return None


def reserve_and_record_order_coupons(
    conn,
    *,
    order_id: str,
    coupons_input: list[dict[str, Any]],
    goods_gross_orig: Decimal,
    order_currency: str,
    ord_us: int,
    rec_us: int,
) -> list[dict[str, Any]]:
    """在创单原子事务中校验优惠券、扣减活动预算池并写入 order_coupons（任一超支直接抛 PromoConflictError 回滚）。"""
    if not coupons_input:
        return []

    applied: list[dict[str, Any]] = []
    campaigns_touched_for_order: set[str] = set()
    order_dec = resolve_currency_decimals(conn, order_currency)

    for idx, item in enumerate(coupons_input):
        if not isinstance(item, dict):
            raise ValidationError(f"coupons[{idx}] 格式非法")
        coupon_id_raw = item.get("coupon_id")
        coupon_id = str(coupon_id_raw).strip() if coupon_id_raw else None
        camp_row = None
        bound_row = None

        if coupon_id:
            bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()
            if bound_row is not None:
                if str(bound_row["status"]) != "ISSUED":
                    raise PromoConflictError("COUPON_ALREADY_USED", f"优惠券 {coupon_id} 已被使用")
                if bound_row["expires_at_us"] is not None and ord_us > int(bound_row["expires_at_us"]):
                    raise PromoConflictError("COUPON_EXPIRED", f"优惠券 {coupon_id} 已过期")
                camp_row = conn.execute(
                    "SELECT * FROM campaigns WHERE campaign_id=?",
                    (bound_row["campaign_id"],),
                ).fetchone()
                if camp_row is None:
                    raise PromoNotFoundError("CAMPAIGN_NOT_FOUND", f"活动 {bound_row['campaign_id']} 不存在")

        if bound_row is not None and camp_row is not None:
            camp_id = str(camp_row["campaign_id"])
            dec = int(camp_row["currency_decimals"])
            discount = q(_d(bound_row["discount_amount"]), dec)
            p_ratio = _d(camp_row["platform_ratio"])
            a_ratio = _d(camp_row["agent_ratio"])
            m_ratio = _d(camp_row["merchant_ratio"])
            allowed_cats = json.loads(camp_row["allowed_categories_json"])
        else:
            camp_id_raw = item.get("campaign_id")
            camp_id = str(camp_id_raw).strip() if camp_id_raw else None
            if camp_id:
                camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (camp_id,)).fetchone()
                if camp_row is None:
                    raise PromoNotFoundError("CAMPAIGN_NOT_FOUND", f"活动 {camp_id} 不存在")
                dec = int(camp_row["currency_decimals"])
                p_ratio = to_dec(item.get("platform_ratio", camp_row["platform_ratio"]), "platform_ratio")
                a_ratio = to_dec(item.get("agent_ratio", camp_row["agent_ratio"]), "agent_ratio")
                m_ratio = to_dec(item.get("merchant_ratio", camp_row["merchant_ratio"]), "merchant_ratio")
                allowed_cats = (
                    list(item["allowed_categories"])
                    if item.get("allowed_categories") is not None
                    else json.loads(camp_row["allowed_categories_json"])
                )
            else:
                dec = order_dec
                p_ratio = to_dec(item.get("platform_ratio", "0"), "platform_ratio")
                a_ratio = to_dec(item.get("agent_ratio", "0"), "agent_ratio")
                m_ratio = to_dec(item.get("merchant_ratio", "0"), "merchant_ratio")
                allowed_cats = list(item.get("allowed_categories") or [])
            discount = q(to_dec(item.get("discount_amount"), f"coupons[{idx}].discount_amount"), dec)

        if discount <= ZERO:
            raise ValidationError(f"coupons[{idx}].discount_amount 必须大于 0")
        if p_ratio < ZERO or a_ratio < ZERO or m_ratio < ZERO:
            raise ValidationError(f"coupons[{idx}] 出资比例不能为负")
        if p_ratio + a_ratio + m_ratio != ONE:
            raise ValidationError(f"coupons[{idx}] 三方出资比例之和必须等于 1")

        p_sub = q(discount * p_ratio, dec)
        a_sub = q(discount * a_ratio, dec)
        m_disc = discount - p_sub - a_sub
        budget_charge = p_sub + a_sub

        if camp_row is not None:
            if ord_us < int(camp_row["effective_from_us"]):
                raise PromoConflictError("CAMPAIGN_NOT_ACTIVE", f"活动 {camp_id} 尚未生效")
            if camp_row["effective_to_us"] is not None and ord_us > int(camp_row["effective_to_us"]):
                raise PromoConflictError("CAMPAIGN_EXPIRED", f"活动 {camp_id} 已结束")
            min_amt = _d(camp_row["min_order_amount"])
            if goods_gross_orig < min_amt:
                raise PromoConflictError("CAMPAIGN_MIN_ORDER_NOT_MET", f"订单金额未满足活动门槛 {min_amt}")
            cap = _d(camp_row["budget_cap"])
            used = _d(camp_row["budget_used"])
            if used + budget_charge > cap:
                raise PromoConflictError("CAMPAIGN_BUDGET_EXHAUSTED", f"活动 {camp_id} 预算不足")
            inc_ord = 0 if camp_id in campaigns_touched_for_order else 1
            campaigns_touched_for_order.add(camp_id)
            conn.execute(
                "UPDATE campaigns SET budget_used=?, orders_count=orders_count+? WHERE campaign_id=?",
                (fmt_dec(used + budget_charge), inc_ord, camp_id),
            )
            conn.execute(
                """
                INSERT INTO campaign_events(campaign_id, order_id, coupon_id, event_type, subsidy_amount, recorded_at_us)
                VALUES (?, ?, ?, 'CONSUME', ?, ?)
                """,
                (camp_id, order_id, coupon_id, fmt_dec(budget_charge), rec_us),
            )

        if bound_row is not None and coupon_id:
            conn.execute(
                "UPDATE coupons SET status='USED', used_order_id=?, used_at_us=? WHERE coupon_id=?",
                (order_id, ord_us, coupon_id),
            )

        conn.execute(
            """
            INSERT INTO order_coupons(
                order_id, coupon_id, campaign_id, discount_amount,
                platform_subsidy, agent_subsidy, merchant_discount,
                budget_consumed, allowed_categories_json, restored
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                order_id,
                coupon_id,
                camp_id,
                fmt_dec(discount),
                fmt_dec(p_sub),
                fmt_dec(a_sub),
                fmt_dec(m_disc),
                fmt_dec(budget_charge) if camp_row is not None else "0",
                json_dumps(allowed_cats),
            ),
        )
        applied.append(
            {
                "coupon_id": coupon_id,
                "campaign_id": camp_id,
                "discount_amount": fmt_dec(discount),
                "platform_subsidy": fmt_dec(p_sub),
                "agent_subsidy": fmt_dec(a_sub),
                "merchant_discount": fmt_dec(m_disc),
                "allowed_categories": allowed_cats,
            }
        )
    return applied


def load_order_coupons(conn, order_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM order_coupons WHERE order_id=? ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    return [
        {
            "coupon_id": r["coupon_id"],
            "campaign_id": r["campaign_id"],
            "discount_amount": r["discount_amount"],
            "platform_subsidy": r["platform_subsidy"],
            "agent_subsidy": r["agent_subsidy"],
            "merchant_discount": r["merchant_discount"],
            "budget_consumed": r["budget_consumed"],
            "allowed_categories": json.loads(r["allowed_categories_json"]),
            "restored": int(r["restored"]),
        }
        for r in rows
    ]


def restore_order_coupons(conn, order_id: str, rec_us: int) -> None:
    """在 BEFORE_ACCEPT 无责全额取消时退回优惠券与活动预算。"""
    rows = conn.execute(
        "SELECT * FROM order_coupons WHERE order_id=? AND restored=0 ORDER BY seq ASC",
        (order_id,),
    ).fetchall()
    campaigns_restored: set[str] = set()
    for r in rows:
        cid = r["coupon_id"]
        camp_id = r["campaign_id"]
        budget_back = _d(r["budget_consumed"])
        if cid:
            conn.execute(
                "UPDATE coupons SET status='ISSUED', used_order_id=NULL, used_at_us=NULL WHERE coupon_id=? AND used_order_id=?",
                (cid, order_id),
            )
        if camp_id:
            camp = conn.execute("SELECT budget_used, orders_count FROM campaigns WHERE campaign_id=?", (camp_id,)).fetchone()
            if camp is not None:
                new_used = max(ZERO, _d(camp["budget_used"]) - budget_back)
                dec_ord = 0 if camp_id in campaigns_restored else 1
                campaigns_restored.add(camp_id)
                new_cnt = max(0, int(camp["orders_count"]) - dec_ord)
                conn.execute(
                    "UPDATE campaigns SET budget_used=?, orders_count=? WHERE campaign_id=?",
                    (fmt_dec(new_used), new_cnt, camp_id),
                )
                conn.execute(
                    """
                    INSERT INTO campaign_events(campaign_id, order_id, coupon_id, event_type, subsidy_amount, recorded_at_us)
                    VALUES (?, ?, ?, 'RESTORE', ?, ?)
                    """,
                    (camp_id, order_id, cid, fmt_dec(budget_back), rec_us),
                )
        conn.execute("UPDATE order_coupons SET restored=1 WHERE seq=?", (r["seq"],))


class PromoService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def upsert_campaign(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            campaign_id = str(payload.get("campaign_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            currency = str(payload.get("currency") or "").strip().upper()
            if not campaign_id or not country or not currency:
                raise ValidationError("campaign_id, country, currency 不能为空")
            budget_cap = to_dec(payload.get("budget_cap"), "budget_cap")
            p_ratio = to_dec(payload.get("platform_ratio"), "platform_ratio")
            a_ratio = to_dec(payload.get("agent_ratio", "0"), "agent_ratio")
            m_ratio = to_dec(payload.get("merchant_ratio"), "merchant_ratio")
            if budget_cap < ZERO or p_ratio < ZERO or a_ratio < ZERO or m_ratio < ZERO:
                raise ValidationError("预算与出资比例不能为负")
            if p_ratio + a_ratio + m_ratio != ONE:
                raise ValidationError("platform_ratio + agent_ratio + merchant_ratio 必须等于 1")
            min_amt = to_dec(payload.get("min_order_amount", "0"), "min_order_amount")
            if min_amt < ZERO:
                raise ValidationError("min_order_amount 不能为负")
            allowed_cats = payload.get("allowed_categories") or []
            if not isinstance(allowed_cats, list):
                raise ValidationError("allowed_categories 必须为数组")
            eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            eff_to_iso, eff_to_us = parse_iso(payload.get("effective_to"), "effective_to", allow_none=True)
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = eff_iso, eff_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            dec = resolve_currency_decimals(conn, currency)
            cap_q = q(budget_cap, dec)
            existing = conn.execute("SELECT campaign_id FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO campaigns(
                        campaign_id, country, currency, currency_decimals,
                        budget_cap, budget_used, orders_count,
                        platform_ratio, agent_ratio, merchant_ratio,
                        min_order_amount, allowed_categories_json,
                        effective_from, effective_from_us, effective_to, effective_to_us,
                        recorded_at, recorded_at_us
                    ) VALUES (?, ?, ?, ?, ?, '0', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        campaign_id,
                        country,
                        currency,
                        dec,
                        fmt_dec(cap_q),
                        fmt_dec(p_ratio),
                        fmt_dec(a_ratio),
                        fmt_dec(m_ratio),
                        fmt_dec(q(min_amt, dec)),
                        json_dumps([str(c).strip() for c in allowed_cats if str(c).strip()]),
                        eff_iso,
                        eff_us,
                        eff_to_iso,
                        eff_to_us,
                        rec_iso,
                        rec_us,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE campaigns
                    SET country=?, currency=?, currency_decimals=?, budget_cap=?,
                        platform_ratio=?, agent_ratio=?, merchant_ratio=?,
                        min_order_amount=?, allowed_categories_json=?,
                        effective_from=?, effective_from_us=?, effective_to=?, effective_to_us=?,
                        recorded_at=?, recorded_at_us=?
                    WHERE campaign_id=?
                    """,
                    (
                        country,
                        currency,
                        dec,
                        fmt_dec(cap_q),
                        fmt_dec(p_ratio),
                        fmt_dec(a_ratio),
                        fmt_dec(m_ratio),
                        fmt_dec(q(min_amt, dec)),
                        json_dumps([str(c).strip() for c in allowed_cats if str(c).strip()]),
                        eff_iso,
                        eff_us,
                        eff_to_iso,
                        eff_to_us,
                        rec_iso,
                        rec_us,
                        campaign_id,
                    ),
                )

        return 200, {"ok": True, "campaign_id": campaign_id, "budget_cap": fmt_money(cap_q, dec)}

    def get_campaign(self, campaign_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            _, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        conn = self.db.connect()
        try:
            row = conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()
            if row is None:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            dec = int(row["currency_decimals"])
            cap = _d(row["budget_cap"])
            if as_of_us is None:
                used = _d(row["budget_used"])
                orders_count = int(row["orders_count"])
            else:
                evts = conn.execute(
                    "SELECT order_id, event_type, subsidy_amount FROM campaign_events WHERE campaign_id=? AND recorded_at_us <= ? ORDER BY seq ASC",
                    (campaign_id, as_of_us),
                ).fetchall()
                used = ZERO
                per_order_net: dict[str, Decimal] = {}
                for e in evts:
                    amt = _d(e["subsidy_amount"])
                    oid = str(e["order_id"])
                    if e["event_type"] == "CONSUME":
                        used += amt
                        per_order_net[oid] = per_order_net.get(oid, ZERO) + amt
                    else:
                        used -= amt
                        per_order_net[oid] = per_order_net.get(oid, ZERO) - amt
                used = max(ZERO, used)
                orders_count = sum(1 for v in per_order_net.values() if v > ZERO)
            return 200, {
                "ok": True,
                "campaign_id": campaign_id,
                "currency": str(row["currency"]),
                "budget_cap": fmt_money(cap, dec),
                "budget_used": fmt_money(used, dec),
                "budget_remaining": fmt_money(max(ZERO, cap - used), dec),
                "orders_count": orders_count,
            }
        finally:
            conn.close()

    def bind_coupon(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            coupon_id = str(payload.get("coupon_id") or "").strip()
            campaign_id = str(payload.get("campaign_id") or "").strip()
            if not coupon_id or not campaign_id:
                raise ValidationError("coupon_id, campaign_id 不能为空")
            discount = to_dec(payload.get("discount_amount"), "discount_amount")
            if discount <= ZERO:
                raise ValidationError("discount_amount 必须大于 0")
            user_id = str(payload.get("user_id") or "").strip() or None
            exp_iso, exp_us = parse_iso(payload.get("expires_at"), "expires_at", allow_none=True)
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = now_utc()
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT coupon_id, campaign_id, status FROM coupons WHERE coupon_id=?",
                (coupon_id,),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "coupon_id": existing["coupon_id"],
                    "campaign_id": existing["campaign_id"],
                    "status": existing["status"],
                }
            camp = conn.execute(
                "SELECT currency_decimals FROM campaigns WHERE campaign_id=?",
                (campaign_id,),
            ).fetchone()
            if camp is None:
                return 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND"}
            dec = int(camp["currency_decimals"])
            conn.execute(
                """
                INSERT INTO coupons(
                    coupon_id, campaign_id, discount_amount, user_id,
                    expires_at, expires_at_us, recorded_at, recorded_at_us, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'ISSUED')
                """,
                (coupon_id, campaign_id, fmt_dec(q(discount, dec)), user_id, exp_iso, exp_us, rec_iso, rec_us),
            )
        return 200, {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}

    def override_contract(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            contract_id = str(payload.get("contract_id") or "").strip()
            target_id = str(payload.get("target_id") or "").strip()
            target_type = str(payload.get("target_type") or "").strip().upper()
            if not contract_id or not target_id:
                raise ValidationError("contract_id, target_id 不能为空")
            if target_type not in ("MERCHANT", "STORE"):
                raise ValidationError(f"非法 target_type: {target_type}")
            comm_tiers = payload.get("commission_tiers") or []
            if not isinstance(comm_tiers, list):
                raise ValidationError("commission_tiers 必须为数组")
            norm_tiers = []
            for t in comm_tiers:
                min_g = to_dec(t.get("min_gmv", "0"), "commission_tiers.min_gmv")
                max_g = to_dec(t.get("max_gmv"), "commission_tiers.max_gmv", allow_none=True)
                p_r = to_dec(t.get("platform_rate", "0"), "commission_tiers.platform_rate")
                a_r = to_dec(t.get("agent_rate", "0"), "commission_tiers.agent_rate")
                norm_tiers.append(
                    {
                        "min_gmv": fmt_dec(min_g),
                        "max_gmv": None if max_g is None else fmt_dec(max_g),
                        "platform_rate": fmt_dec(p_r),
                        "agent_rate": fmt_dec(a_r),
                    }
                )
            delay_raw = payload.get("settlement_delay_days")
            delay_days = None if delay_raw is None else to_int(delay_raw, "settlement_delay_days", min_value=0)
            eff_iso, eff_us = parse_iso(payload.get("effective_from"), "effective_from")
            eff_to_iso, eff_to_us = parse_iso(payload.get("effective_to"), "effective_to", allow_none=True)
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = eff_iso, eff_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT contract_id, target_id FROM contracts WHERE contract_id=?",
                (contract_id,),
            ).fetchone()
            if existing is not None:
                return 200, {"ok": True, "contract_id": existing["contract_id"], "target_id": existing["target_id"]}
            conn.execute(
                """
                INSERT INTO contracts(
                    contract_id, target_id, target_type, commission_tiers_json,
                    settlement_delay_days, effective_from, effective_from_us,
                    effective_to, effective_to_us, recorded_at, recorded_at_us
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    contract_id,
                    target_id,
                    target_type,
                    json_dumps(norm_tiers),
                    delay_days,
                    eff_iso,
                    eff_us,
                    eff_to_iso,
                    eff_to_us,
                    rec_iso,
                    rec_us,
                ),
            )
        return 200, {"ok": True, "contract_id": contract_id, "target_id": target_id}
