# -*- coding: utf-8 -*-
"""三方联合营销活动预算池、单次预绑券核销、多税率行分摊与无责取消预算退回服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.rules import get_currency_decimals
from core.utils import (
    BizError,
    allocate_proportional,
    fmt_money,
    parse_iso_ts,
    quantize_money,
    to_dec,
)
from db import TrackedConnection


def upsert_campaign(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    effective_from = str(payload.get("effective_from") or "").strip()
    raw_eff_to = payload.get("effective_to")
    effective_to = str(raw_eff_to).strip() if raw_eff_to is not None and str(raw_eff_to).strip() else None
    recorded_at = str(payload.get("recorded_at") or effective_from).strip()

    if not campaign_id or not country or not currency or not effective_from:
        raise BizError(400, "INVALID_CAMPAIGN", "campaign_id, country, currency, effective_from 不能为空")

    decimals = get_currency_decimals(conn, currency)
    budget_cap = quantize_money(to_dec(payload.get("budget_cap"), "budget_cap", allow_neg=False, allow_zero=True), decimals)
    p_ratio = to_dec(payload.get("platform_ratio"), "platform_ratio", allow_neg=False, allow_zero=True)
    a_ratio = to_dec(payload.get("agent_ratio", "0.00"), "agent_ratio", allow_neg=False, allow_zero=True)
    m_ratio = to_dec(payload.get("merchant_ratio"), "merchant_ratio", allow_neg=False, allow_zero=True)
    if (p_ratio + a_ratio + m_ratio) != Decimal("1"):
        raise BizError(400, "INVALID_CAMPAIGN_RATIOS", "platform_ratio + agent_ratio + merchant_ratio 必须严格等于 1")

    min_ord = quantize_money(to_dec(payload.get("min_order_amount", "0"), "min_order_amount"), decimals)
    raw_cats = payload.get("allowed_categories") or []
    if not isinstance(raw_cats, list):
        raise BizError(400, "INVALID_CATEGORIES", "allowed_categories 必须为数组")
    allowed_cats = [str(c).strip().upper() for c in raw_cats if str(c).strip()]

    eff_from_ts = parse_iso_ts(effective_from, "effective_from")
    eff_to_ts = parse_iso_ts(effective_to, "effective_to") if effective_to else None
    if eff_to_ts is not None and eff_to_ts <= eff_from_ts:
        raise BizError(400, "INVALID_EFFECTIVE_RANGE", "effective_to 必须晚于 effective_from")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if existing is not None:
        used = Decimal(existing["budget_used"])
        if budget_cap < used:
            raise BizError(409, "BUDGET_CAP_BELOW_USED", f"新预算上限 {budget_cap} 低于已消耗预算 {used}")
        conn.execute(
            """
            UPDATE campaigns SET
                country = ?, currency = ?, budget_cap = ?,
                platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                min_order_amount = ?, allowed_categories_json = ?,
                effective_from = ?, effective_from_ts = ?,
                effective_to = ?, effective_to_ts = ?,
                recorded_at = ?, recorded_at_ts = ?
            WHERE campaign_id = ?
            """,
            (
                country,
                currency,
                fmt_money(budget_cap, decimals),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                fmt_money(min_ord, decimals),
                json.dumps(allowed_cats, ensure_ascii=False),
                effective_from,
                eff_from_ts,
                effective_to,
                eff_to_ts,
                recorded_at,
                rec_ts,
                campaign_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO campaigns (
                campaign_id, country, currency, budget_cap, budget_used, orders_count,
                platform_ratio, agent_ratio, merchant_ratio, min_order_amount,
                allowed_categories_json, effective_from, effective_from_ts,
                effective_to, effective_to_ts, recorded_at, recorded_at_ts
            ) VALUES (?, ?, ?, ?, '0', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                country,
                currency,
                fmt_money(budget_cap, decimals),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                fmt_money(min_ord, decimals),
                json.dumps(allowed_cats, ensure_ascii=False),
                effective_from,
                eff_from_ts,
                effective_to,
                eff_to_ts,
                recorded_at,
                rec_ts,
            ),
        )

    conn.execute(
        """
        INSERT INTO campaign_versions (campaign_id, currency, budget_cap, recorded_at, recorded_at_ts)
        VALUES (?, ?, ?, ?, ?)
        """,
        (campaign_id, currency, fmt_money(budget_cap, decimals), recorded_at, rec_ts),
    )
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "budget_cap": fmt_money(budget_cap, decimals),
    }


def get_campaign(
    conn: TrackedConnection,
    campaign_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    if as_of_ts is None:
        row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
        if row is None:
            raise BizError(404, "CAMPAIGN_NOT_FOUND", f"营销活动不存在: {campaign_id}")
        ccy = str(row["currency"])
        decimals = get_currency_decimals(conn, ccy)
        cap = Decimal(row["budget_cap"])
        used = Decimal(row["budget_used"])
        rem = quantize_money(cap - used, decimals)
        return 200, {
            "ok": True,
            "campaign_id": campaign_id,
            "currency": ccy,
            "budget_cap": fmt_money(cap, decimals),
            "budget_used": fmt_money(used, decimals),
            "budget_remaining": fmt_money(rem, decimals),
            "orders_count": int(row["orders_count"]),
        }

    ver = conn.execute(
        """
        SELECT currency, budget_cap FROM campaign_versions
        WHERE campaign_id = ? AND recorded_at_ts <= ?
        ORDER BY recorded_at_ts DESC, seq DESC
        LIMIT 1
        """,
        (campaign_id, as_of_ts),
    ).fetchone()
    if ver is None:
        raise BizError(404, "CAMPAIGN_NOT_FOUND", f"在 as_of={as_of_raw} 时营销活动不存在: {campaign_id}")

    ccy = str(ver["currency"])
    decimals = get_currency_decimals(conn, ccy)
    cap = Decimal(ver["budget_cap"])
    evts = conn.execute(
        """
        SELECT budget_delta, orders_delta FROM campaign_usage_events
        WHERE campaign_id = ? AND recorded_at_ts <= ?
        ORDER BY seq ASC
        """,
        (campaign_id, as_of_ts),
    ).fetchall()
    used = sum((Decimal(r["budget_delta"]) for r in evts), Decimal("0"))
    cnt = sum((int(r["orders_delta"]) for r in evts), 0)
    rem = quantize_money(cap - used, decimals)
    return 200, {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": ccy,
        "budget_cap": fmt_money(cap, decimals),
        "budget_used": fmt_money(used, decimals),
        "budget_remaining": fmt_money(rem, decimals),
        "orders_count": cnt,
    }


def bind_coupon(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    user_id = str(payload.get("user_id") or "").strip()
    raw_exp = payload.get("expires_at")
    expires_at = str(raw_exp).strip() if raw_exp is not None and str(raw_exp).strip() else None
    recorded_at = str(payload.get("recorded_at") or "").strip()

    if not coupon_id or not campaign_id or not recorded_at:
        raise BizError(400, "INVALID_COUPON_BIND", "coupon_id, campaign_id, recorded_at 不能为空")

    camp = conn.execute("SELECT currency FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None:
        raise BizError(404, "CAMPAIGN_NOT_FOUND", f"关联营销活动不存在: {campaign_id}")

    decimals = get_currency_decimals(conn, str(camp["currency"]))
    disc = quantize_money(to_dec(payload.get("discount_amount"), "discount_amount", allow_neg=False, allow_zero=False), decimals)
    exp_ts = parse_iso_ts(expires_at, "expires_at") if expires_at else None
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute("SELECT * FROM bound_coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing is not None:
        if (
            existing["campaign_id"] == campaign_id
            and Decimal(existing["discount_amount"]) == disc
            and existing["status"] == "ISSUED"
        ):
            return 200, {
                "ok": True,
                "coupon_id": coupon_id,
                "campaign_id": campaign_id,
                "status": "ISSUED",
            }
        raise BizError(409, "COUPON_ALREADY_BOUND", f"优惠券 {coupon_id} 已存在冲突或已被核销")

    resp = {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}
    conn.execute(
        """
        INSERT INTO bound_coupons (
            coupon_id, campaign_id, discount_amount, user_id, status,
            used_order_id, expires_at, expires_at_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, 'ISSUED', NULL, ?, ?, ?, ?)
        """,
        (coupon_id, campaign_id, fmt_money(disc, decimals), user_id, expires_at, exp_ts, recorded_at, rec_ts),
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO processed_events (scope, event_id, target_id, response_json, recorded_at_ts)
        VALUES ('COUPON_BIND', ?, ?, ?, ?)
        """,
        (coupon_id, campaign_id, json.dumps(resp, ensure_ascii=False), rec_ts),
    )
    return 200, resp


def reserve_order_coupons(
    conn: TrackedConnection,
    *,
    order_id: str,
    order_currency: str,
    fx_to_camp_default: Decimal,
    lines: list[dict[str, Any]],
    coupons: list[Any],
    ordered_at_ts: int,
    recorded_at: str,
    recorded_at_ts: int,
) -> tuple[Decimal, list[dict[str, Any]]]:
    """核销订单优惠券、校验并原子扣减活动池剩余预算，返回 (total_discount_ord_ccy, coupon_usage_records)。"""
    if not coupons:
        return Decimal("0"), []

    ord_decimals = get_currency_decimals(conn, order_currency)
    line_amounts = [
        quantize_money(Decimal(ln["unit_price"]) * Decimal(int(ln["qty"])), ord_decimals)
        for ln in lines
    ]
    rem_line_amounts = list(line_amounts)
    items_total_ord = sum(line_amounts, Decimal("0"))

    seen_cpn_ids: set[str] = set()
    usage_records: list[dict[str, Any]] = []
    camp_subsidy_totals: dict[str, Decimal] = {}

    for idx, raw_c in enumerate(coupons):
        if not isinstance(raw_c, dict):
            raise BizError(400, "INVALID_COUPON", f"coupons[{idx}] 必须为对象")
        cpn_id = str(raw_c.get("coupon_id") or f"ADHOC_{order_id}_{idx}").strip()
        if cpn_id in seen_cpn_ids:
            raise BizError(409, "DUPLICATE_COUPON_IN_ORDER", f"同一订单重复传入优惠券: {cpn_id}")
        seen_cpn_ids.add(cpn_id)

        bound = conn.execute("SELECT * FROM bound_coupons WHERE coupon_id = ?", (cpn_id,)).fetchone()
        is_bound = bound is not None

        if is_bound:
            if bound["status"] != "ISSUED":
                raise BizError(409, "COUPON_ALREADY_USED", f"单次优惠券 {cpn_id} 已被核销")
            if bound["expires_at_ts"] is not None and ordered_at_ts >= int(bound["expires_at_ts"]):
                raise BizError(409, "COUPON_EXPIRED", f"优惠券 {cpn_id} 已过期")
            camp_id = str(bound["campaign_id"])
            camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
            if camp is None:
                raise BizError(404, "CAMPAIGN_NOT_FOUND", f"活动池不存在: {camp_id}")
            disc_amt = quantize_money(Decimal(bound["discount_amount"]), ord_decimals)
            p_ratio = Decimal(camp["platform_ratio"])
            a_ratio = Decimal(camp["agent_ratio"])
            m_ratio = Decimal(camp["merchant_ratio"])
            allowed_cats = json.loads(camp["allowed_categories_json"] or "[]")
            min_ord_amt = Decimal(camp["min_order_amount"])
        else:
            raw_camp_id = raw_c.get("campaign_id")
            camp_id = str(raw_camp_id).strip() if raw_camp_id is not None and str(raw_camp_id).strip() else ""
            camp = None
            if camp_id:
                camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
                if camp is None:
                    raise BizError(404, "CAMPAIGN_NOT_FOUND", f"活动池不存在: {camp_id}")

            disc_amt = quantize_money(
                to_dec(raw_c.get("discount_amount"), f"coupons[{idx}].discount_amount", allow_neg=False, allow_zero=False),
                ord_decimals,
            )
            p_ratio = to_dec(
                raw_c["platform_ratio"] if raw_c.get("platform_ratio") is not None else (camp["platform_ratio"] if camp else None),
                f"coupons[{idx}].platform_ratio",
            )
            a_ratio = to_dec(
                raw_c["agent_ratio"] if raw_c.get("agent_ratio") is not None else (camp["agent_ratio"] if camp else "0.00"),
                f"coupons[{idx}].agent_ratio",
            )
            m_ratio = to_dec(
                raw_c["merchant_ratio"] if raw_c.get("merchant_ratio") is not None else (camp["merchant_ratio"] if camp else None),
                f"coupons[{idx}].merchant_ratio",
            )
            if (p_ratio + a_ratio + m_ratio) != Decimal("1"):
                raise BizError(400, "INVALID_COUPON_RATIOS", "优惠券三方出资比例之和必须等于 1")

            if raw_c.get("allowed_categories") is not None:
                allowed_cats = [str(x).strip().upper() for x in raw_c["allowed_categories"] if str(x).strip()]
            elif camp is not None:
                allowed_cats = json.loads(camp["allowed_categories_json"] or "[]")
            else:
                allowed_cats = []
            min_ord_amt = Decimal(camp["min_order_amount"]) if camp is not None else Decimal("0")

        # 若关联活动池，校验活动有效期与最低门槛
        if camp is not None:
            if ordered_at_ts < int(camp["effective_from_ts"]) or (
                camp["effective_to_ts"] is not None and ordered_at_ts > int(camp["effective_to_ts"])
            ):
                raise BizError(409, "CAMPAIGN_NOT_ACTIVE", f"营销活动 {camp_id} 在下单时刻未生效或已结束")
            if items_total_ord < min_ord_amt:
                raise BizError(409, "BELOW_MIN_ORDER_AMOUNT", f"订单商品额 {items_total_ord} 未达到活动门槛 {min_ord_amt}")

        # 筛选命中品类的商品行，按原价占比分摊券面折扣
        eligible_indices = [
            i for i, ln in enumerate(lines)
            if rem_line_amounts[i] > Decimal("0")
            and (len(allowed_cats) == 0 or str(ln["category"]).upper() in allowed_cats)
        ]
        if not eligible_indices:
            raise BizError(409, "COUPON_CATEGORY_MISMATCH", f"优惠券 {cpn_id} 无匹配品类的商品行")

        eligible_weights = [line_amounts[i] for i in eligible_indices]
        eligible_rem_sum = sum((rem_line_amounts[i] for i in eligible_indices), Decimal("0"))
        if disc_amt > eligible_rem_sum:
            raise BizError(400, "DISCOUNT_EXCEEDS_ITEMS", f"优惠券金额 {disc_amt} 超过可抵扣商品总额 {eligible_rem_sum}")

        line_disc_shares = allocate_proportional(disc_amt, eligible_weights, ord_decimals)
        line_merch_shares: dict[str, str] = {}
        merch_disc_total = quantize_money(disc_amt * m_ratio, ord_decimals)
        agent_disc_total = quantize_money(disc_amt * a_ratio, ord_decimals)
        plat_disc_total = quantize_money(disc_amt - merch_disc_total - agent_disc_total, ord_decimals)

        # 将商家自担折扣按各行总折扣占比切分到明细行（尾差闭合，严格等于 merch_disc_total）
        per_elig_merch = allocate_proportional(merch_disc_total, line_disc_shares, ord_decimals)
        for k, line_i in enumerate(eligible_indices):
            rem_line_amounts[line_i] = quantize_money(rem_line_amounts[line_i] - line_disc_shares[k], ord_decimals)
            lid = str(lines[line_i]["line_id"])
            line_merch_shares[lid] = fmt_money(per_elig_merch[k], ord_decimals)

        subsidy_ord = quantize_money(plat_disc_total + agent_disc_total, ord_decimals)
        subsidy_camp = Decimal("0")
        if camp is not None:
            camp_ccy = str(camp["currency"]).upper()
            camp_dec = get_currency_decimals(conn, camp_ccy)
            conv_fx = Decimal("1") if camp_ccy == order_currency.upper() else fx_to_camp_default
            subsidy_camp = quantize_money(subsidy_ord * conv_fx, camp_dec)
            camp_subsidy_totals[camp_id] = quantize_money(
                camp_subsidy_totals.get(camp_id, Decimal("0")) + subsidy_camp,
                camp_dec,
            )

        if is_bound:
            conn.execute(
                "UPDATE bound_coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, cpn_id),
            )

        usage_records.append({
            "coupon_id": cpn_id,
            "campaign_id": camp_id or None,
            "is_bound": is_bound,
            "discount_amount": fmt_money(disc_amt, ord_decimals),
            "platform_disc": fmt_money(plat_disc_total, ord_decimals),
            "agent_disc": fmt_money(agent_disc_total, ord_decimals),
            "merchant_disc": fmt_money(merch_disc_total, ord_decimals),
            "subsidy_camp_ccy": str(subsidy_camp),
            "line_merchant_discounts": line_merch_shares,
            "line_total_discounts": {
                str(lines[eligible_indices[k]]["line_id"]): fmt_money(line_disc_shares[k], ord_decimals)
                for k in range(len(eligible_indices))
            },
        })

    # 统一在当前写事务锁下校验并原子扣减所有涉及的活动预算，杜绝并发超支
    for camp_id, add_used in camp_subsidy_totals.items():
        camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
        camp_dec = get_currency_decimals(conn, str(camp["currency"]))
        cur_used = Decimal(camp["budget_used"])
        cap = Decimal(camp["budget_cap"])
        new_used = quantize_money(cur_used + add_used, camp_dec)
        if new_used > cap:
            raise BizError(
                409,
                "CAMPAIGN_BUDGET_EXCEEDED",
                f"活动 {camp_id} 剩余预算不足（需 {add_used}，剩余 {cap - cur_used}）",
            )
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = orders_count + 1 WHERE campaign_id = ?",
            (fmt_money(new_used, camp_dec), camp_id),
        )
        conn.execute(
            """
            INSERT INTO campaign_usage_events (
                campaign_id, order_id, budget_delta, orders_delta, recorded_at, recorded_at_ts
            ) VALUES (?, ?, ?, 1, ?, ?)
            """,
            (camp_id, order_id, fmt_money(add_used, camp_dec), recorded_at, recorded_at_ts),
        )

    total_disc = sum((Decimal(u["discount_amount"]) for u in usage_records), Decimal("0"))
    return total_disc, usage_records


def release_order_coupons_on_void_cancel(
    conn: TrackedConnection,
    *,
    order_id: str,
    coupon_usage_records: list[dict[str, Any]],
    recorded_at: str,
    recorded_at_ts: int,
) -> None:
    """当订单在 BEFORE_ACCEPT（或平台/商家全责全额退还）取消时，退回预绑券可用状态并归还活动池预算。"""
    if not coupon_usage_records:
        return

    camp_refunds: dict[str, Decimal] = {}
    for u in coupon_usage_records:
        if u.get("is_bound"):
            conn.execute(
                "UPDATE bound_coupons SET status = 'ISSUED', used_order_id = NULL WHERE coupon_id = ? AND used_order_id = ?",
                (u["coupon_id"], order_id),
            )
        camp_id = u.get("campaign_id")
        if camp_id:
            sub = Decimal(u.get("subsidy_camp_ccy") or "0")
            camp_refunds[camp_id] = camp_refunds.get(camp_id, Decimal("0")) + sub

    for camp_id, sub_refund in camp_refunds.items():
        camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
        if camp is None:
            continue
        camp_dec = get_currency_decimals(conn, str(camp["currency"]))
        cur_used = Decimal(camp["budget_used"])
        new_used = max(Decimal("0"), quantize_money(cur_used - sub_refund, camp_dec))
        new_cnt = max(0, int(camp["orders_count"]) - 1)
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
            (fmt_money(new_used, camp_dec), new_cnt, camp_id),
        )
        conn.execute(
            """
            INSERT INTO campaign_usage_events (
                campaign_id, order_id, budget_delta, orders_delta, recorded_at, recorded_at_ts
            ) VALUES (?, ?, ?, -1, ?, ?)
            """,
            (camp_id, order_id, fmt_money(-sub_refund, camp_dec), recorded_at, recorded_at_ts),
        )
