# -*- coding: utf-8 -*-
"""三方联合营销活动预算池（#13–#15）、单次核销券防重与多税率品类优惠分摊服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_any_stage_fault
from errors import ApiError
from rules import get_currency_decimals
from utils import (
    allocate_proportional,
    fmt_amount,
    iso_epoch_ms,
    normalize_iso,
    parse_non_neg_decimal,
    parse_pos_decimal,
    quantize_amount,
)


def upsert_campaign_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()

    if not campaign_id or not country or not currency:
        raise ApiError(400, "INVALID_PAYLOAD", "campaign_id、country、currency 不能为空")

    decimals = get_currency_decimals(conn, currency)
    budget_cap = quantize_amount(parse_non_neg_decimal(payload.get("budget_cap"), "budget_cap"), decimals)
    p_ratio = parse_non_neg_decimal(payload.get("platform_ratio", "0"), "platform_ratio")
    a_ratio = parse_non_neg_decimal(payload.get("agent_ratio", "0"), "agent_ratio")
    m_ratio = parse_non_neg_decimal(payload.get("merchant_ratio", "0"), "merchant_ratio")
    if p_ratio + a_ratio + m_ratio != Decimal("1"):
        raise ApiError(400, "INVALID_RATIOS", "platform_ratio + agent_ratio + merchant_ratio 必须严格等于 1")

    min_ord = quantize_amount(parse_non_neg_decimal(payload.get("min_order_amount", "0"), "min_order_amount"), decimals)
    allowed_in = payload.get("allowed_categories") or []
    if not isinstance(allowed_in, list):
        raise ApiError(400, "INVALID_CATEGORIES", "allowed_categories 必须为数组")
    allowed_cats = [str(c).strip().upper() for c in allowed_in if str(c).strip()]

    eff_from_raw = payload.get("effective_from")
    eff_from_iso = normalize_iso(eff_from_raw, "effective_from")
    eff_from_ms = iso_epoch_ms(eff_from_iso, "effective_from")

    eff_to_raw = payload.get("effective_to")
    eff_to_iso = normalize_iso(eff_to_raw, "effective_to") if eff_to_raw else None
    eff_to_ms = iso_epoch_ms(eff_to_iso, "effective_to") if eff_to_iso else None
    if eff_to_ms is not None and eff_to_ms <= eff_from_ms:
        raise ApiError(400, "INVALID_EFFECTIVE_RANGE", "effective_to 必须晚于 effective_from")

    rec_raw = payload.get("recorded_at") or eff_from_raw
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    existing = conn.execute(
        "SELECT budget_used FROM campaigns WHERE campaign_id = ?",
        (campaign_id,),
    ).fetchone()
    if existing is not None:
        used_now = Decimal(existing["budget_used"])
        if budget_cap < used_now:
            raise ApiError(409, "BUDGET_CAP_BELOW_USED", "新预算上限不能低于已消耗预算")
        conn.execute(
            """
            UPDATE campaigns
            SET country = ?, currency = ?, currency_decimals = ?, budget_cap = ?,
                platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                min_order_amount = ?, allowed_categories_json = ?,
                effective_from = ?, effective_from_ms = ?,
                effective_to = ?, effective_to_ms = ?,
                recorded_at = ?, recorded_ms = ?
            WHERE campaign_id = ?
            """,
            (
                country,
                currency,
                decimals,
                str(budget_cap),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                str(min_ord),
                json.dumps(allowed_cats, ensure_ascii=False),
                eff_from_iso,
                eff_from_ms,
                eff_to_iso,
                eff_to_ms,
                rec_iso,
                rec_ms,
                campaign_id,
            ),
        )
    else:
        conn.execute(
            """
            INSERT INTO campaigns (
                campaign_id, country, currency, currency_decimals, budget_cap, budget_used, orders_count,
                platform_ratio, agent_ratio, merchant_ratio, min_order_amount, allowed_categories_json,
                effective_from, effective_from_ms, effective_to, effective_to_ms, recorded_at, recorded_ms
            ) VALUES (?, ?, ?, ?, ?, '0', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id,
                country,
                currency,
                decimals,
                str(budget_cap),
                str(p_ratio),
                str(a_ratio),
                str(m_ratio),
                str(min_ord),
                json.dumps(allowed_cats, ensure_ascii=False),
                eff_from_iso,
                eff_from_ms,
                eff_to_iso,
                eff_to_ms,
                rec_iso,
                rec_ms,
            ),
        )

    check_any_stage_fault("CAMPAIGN_UPSERT")
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "budget_cap": fmt_amount(budget_cap, decimals),
    }


def get_campaign_api(conn: sqlite3.Connection, campaign_id: str, query: dict[str, str]) -> dict[str, Any]:
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if row is None:
        raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"营销活动不存在: {campaign_id}")
    if as_of_ms is not None and int(row["recorded_ms"]) > as_of_ms:
        raise ApiError(404, "CAMPAIGN_NOT_FOUND_AS_OF", f"在 as_of={as_of_raw} 时刻活动尚未创建")

    decimals = int(row["currency_decimals"])
    cap = Decimal(row["budget_cap"])

    if as_of_ms is None:
        used = Decimal(row["budget_used"])
        orders_cnt = int(row["orders_count"])
    else:
        u_rows = conn.execute(
            "SELECT budget_delta, orders_delta FROM campaign_usages WHERE campaign_id = ? AND recorded_ms <= ? ORDER BY seq ASC",
            (campaign_id, as_of_ms),
        ).fetchall()
        used = sum((Decimal(r["budget_delta"]) for r in u_rows), Decimal("0"))
        orders_cnt = sum(int(r["orders_delta"]) for r in u_rows)

    rem = max(Decimal("0"), cap - used)
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_amount(cap, decimals),
        "budget_used": fmt_amount(used, decimals),
        "budget_remaining": fmt_amount(rem, decimals),
        "orders_count": orders_cnt,
    }


def bind_coupon_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    user_id = str(payload.get("user_id") or "").strip()

    if not coupon_id or not campaign_id:
        raise ApiError(400, "INVALID_PAYLOAD", "coupon_id 与 campaign_id 不能为空")

    camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if camp is None:
        raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"关联营销活动不存在: {campaign_id}")

    disc = quantize_amount(
        parse_pos_decimal(payload.get("discount_amount"), "discount_amount"),
        int(camp["currency_decimals"]),
    )

    exp_raw = payload.get("expires_at")
    exp_iso = normalize_iso(exp_raw, "expires_at") if exp_raw else None
    exp_ms = iso_epoch_ms(exp_iso, "expires_at") if exp_iso else None

    rec_raw = payload.get("recorded_at") or camp["recorded_at"]
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    existing = conn.execute("SELECT * FROM bound_coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing is not None:
        if existing["status"] != "ISSUED":
            raise ApiError(409, "COUPON_ALREADY_USED", f"优惠券已核销: {coupon_id}")
        return {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": existing["campaign_id"],
            "status": existing["status"],
            "duplicate": True,
        }

    conn.execute(
        """
        INSERT INTO bound_coupons (
            coupon_id, campaign_id, discount_amount, user_id, status, used_order_id,
            expires_at, expires_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, 'ISSUED', NULL, ?, ?, ?, ?)
        """,
        (coupon_id, campaign_id, str(disc), user_id, exp_iso, exp_ms, rec_iso, rec_ms),
    )
    check_any_stage_fault("COUPON_BIND")
    return {
        "ok": True,
        "coupon_id": coupon_id,
        "campaign_id": campaign_id,
        "status": "ISSUED",
    }


def redeem_and_allocate_coupons(
    conn: sqlite3.Connection,
    *,
    coupons_in: list[dict[str, Any]],
    clean_lines: list[dict[str, Any]],
    fx: Decimal,
    order_currency: str,
    settle_ccy: str,
    ord_dec: int,
    settle_dec: int,
    ordered_iso: str,
    ordered_ms: int,
    rec_iso: str,
    rec_ms: int,
    order_id: str,
) -> tuple[Decimal, list[dict[str, Any]], list[dict[str, Decimal]]]:
    """核销优惠券、扣减活动预算池并计算各商品行的三方折扣分摊。"""
    n_lines = len(clean_lines)
    zero_s = quantize_amount(Decimal("0"), settle_dec)
    line_discounts = [
        {"total": zero_s, "merchant": zero_s, "platform": zero_s, "agent": zero_s}
        for _ in range(n_lines)
    ]
    if not coupons_in:
        return quantize_amount(Decimal("0"), ord_dec), [], line_discounts

    line_orig_settle = [
        quantize_amount(Decimal(ln["unit_price"]) * Decimal(ln["qty"]) * fx, settle_dec)
        for ln in clean_lines
    ]
    total_order_items_settle = sum(line_orig_settle, Decimal("0"))

    seen_coupon_ids: set[str] = set()
    campaign_subsidy_acc: dict[str, Decimal] = {}
    coupon_records: list[dict[str, Any]] = []
    total_disc_ord = Decimal("0")

    for idx, cpn in enumerate(coupons_in):
        if not isinstance(cpn, dict):
            raise ApiError(400, "INVALID_COUPON", f"coupons[{idx}] 必须为对象")

        cid_raw = cpn.get("coupon_id")
        cid = str(cid_raw).strip() if cid_raw is not None and str(cid_raw).strip() else None
        if cid:
            if cid in seen_coupon_ids:
                raise ApiError(409, "DUPLICATE_COUPON_IN_ORDER", f"同一订单重复使用优惠券: {cid}")
            seen_coupon_ids.add(cid)

        bound_row = (
            conn.execute("SELECT * FROM bound_coupons WHERE coupon_id = ?", (cid,)).fetchone()
            if cid
            else None
        )

        is_bound = False
        registered_camp = None

        if bound_row is not None:
            is_bound = True
            if bound_row["status"] != "ISSUED":
                raise ApiError(409, "COUPON_ALREADY_USED", f"优惠券已被使用: {cid}")
            if bound_row["expires_ms"] is not None and ordered_ms > int(bound_row["expires_ms"]):
                raise ApiError(409, "COUPON_EXPIRED", f"优惠券已过期: {cid}")

            camp_id = bound_row["campaign_id"]
            registered_camp = conn.execute(
                "SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)
            ).fetchone()
            if registered_camp is None:
                raise ApiError(404, "CAMPAIGN_NOT_FOUND", f"活动不存在: {camp_id}")

            camp_disc = Decimal(bound_row["discount_amount"])
            if registered_camp["currency"] == settle_ccy:
                disc_settle = quantize_amount(camp_disc, settle_dec)
                disc_ord = quantize_amount(camp_disc / fx, ord_dec) if order_currency != settle_ccy else disc_settle
            else:
                disc_ord = quantize_amount(camp_disc, ord_dec)
                disc_settle = quantize_amount(disc_ord * fx, settle_dec)

            p_ratio = Decimal(registered_camp["platform_ratio"])
            a_ratio = Decimal(registered_camp["agent_ratio"])
            m_ratio = Decimal(registered_camp["merchant_ratio"])
            allowed_cats = json.loads(registered_camp["allowed_categories_json"] or "[]")
        else:
            if cid:
                used_inline = conn.execute(
                    "SELECT order_id FROM used_inline_coupons WHERE coupon_id = ?", (cid,)
                ).fetchone()
                if used_inline is not None:
                    raise ApiError(409, "COUPON_ALREADY_USED", f"临时单次优惠券已被使用: {cid}")

            camp_id_raw = cpn.get("campaign_id")
            camp_id = str(camp_id_raw).strip() if camp_id_raw else None
            if camp_id:
                registered_camp = conn.execute(
                    "SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)
                ).fetchone()

            disc_raw = cpn.get("discount_amount", cpn.get("amount"))
            disc_ord = quantize_amount(parse_pos_decimal(disc_raw, f"coupons[{idx}].discount_amount"), ord_dec)
            disc_settle = quantize_amount(disc_ord * fx, settle_dec)

            if registered_camp is not None:
                p_ratio = parse_non_neg_decimal(cpn.get("platform_ratio", registered_camp["platform_ratio"]), "platform_ratio")
                a_ratio = parse_non_neg_decimal(cpn.get("agent_ratio", registered_camp["agent_ratio"]), "agent_ratio")
                m_ratio = parse_non_neg_decimal(cpn.get("merchant_ratio", registered_camp["merchant_ratio"]), "merchant_ratio")
                allowed_in = cpn.get("allowed_categories")
                allowed_cats = (
                    [str(x).strip().upper() for x in allowed_in if str(x).strip()]
                    if allowed_in is not None
                    else json.loads(registered_camp["allowed_categories_json"] or "[]")
                )
            else:
                p_ratio = parse_non_neg_decimal(cpn.get("platform_ratio", "0"), "platform_ratio")
                a_ratio = parse_non_neg_decimal(cpn.get("agent_ratio", "0.00"), "agent_ratio")
                m_ratio = parse_non_neg_decimal(cpn.get("merchant_ratio", "0"), "merchant_ratio")
                allowed_in = cpn.get("allowed_categories") or []
                allowed_cats = [str(x).strip().upper() for x in allowed_in if str(x).strip()]

            if p_ratio + a_ratio + m_ratio != Decimal("1"):
                raise ApiError(400, "INVALID_COUPON_RATIOS", "优惠券三方出资比例之和必须等于 1")

        if registered_camp is not None:
            if ordered_ms < int(registered_camp["effective_from_ms"]):
                raise ApiError(409, "CAMPAIGN_NOT_STARTED", f"营销活动尚未生效: {camp_id}")
            if registered_camp["effective_to_ms"] is not None and ordered_ms > int(registered_camp["effective_to_ms"]):
                raise ApiError(409, "CAMPAIGN_ENDED", f"营销活动已结束: {camp_id}")
            min_ord_amt = Decimal(registered_camp["min_order_amount"])
            if total_order_items_settle < min_ord_amt:
                raise ApiError(409, "BELOW_MIN_ORDER_AMOUNT", f"未达活动最低门槛 {min_ord_amt}")

        eligible_indices: list[int] = []
        for l_idx, ln in enumerate(clean_lines):
            rem_line = line_orig_settle[l_idx] - line_discounts[l_idx]["total"]
            if rem_line <= Decimal("0"):
                continue
            if not allowed_cats or ln["category"] in allowed_cats:
                eligible_indices.append(l_idx)

        if not eligible_indices:
            raise ApiError(409, "NO_ELIGIBLE_CATEGORY_LINES", "订单中无符合优惠券限定品类的商品行")

        eligible_weights = [line_orig_settle[i] for i in eligible_indices]
        eligible_rem_sum = sum((line_orig_settle[i] - line_discounts[i]["total"] for i in eligible_indices), Decimal("0"))
        if disc_settle > eligible_rem_sum:
            raise ApiError(400, "DISCOUNT_EXCEEDS_ITEMS", "优惠券抵扣金额超过命中商品行总额")

        m_disc = quantize_amount(disc_settle * m_ratio, settle_dec)
        a_disc = quantize_amount(disc_settle * a_ratio, settle_dec)
        p_disc = disc_settle - m_disc - a_disc
        subsidy_needed = p_disc + a_disc

        if registered_camp is not None:
            cid_camp = registered_camp["campaign_id"]
            campaign_subsidy_acc[cid_camp] = campaign_subsidy_acc.get(cid_camp, Decimal("0")) + subsidy_needed

        alloc_tot = allocate_proportional(disc_settle, eligible_weights, settle_dec)
        alloc_m = allocate_proportional(m_disc, alloc_tot, settle_dec)
        alloc_a = allocate_proportional(a_disc, alloc_tot, settle_dec)
        for pos, l_idx in enumerate(eligible_indices):
            lt = alloc_tot[pos]
            lm = alloc_m[pos]
            la = alloc_a[pos]
            lp = lt - lm - la
            line_discounts[l_idx]["total"] += lt
            line_discounts[l_idx]["merchant"] += lm
            line_discounts[l_idx]["agent"] += la
            line_discounts[l_idx]["platform"] += lp

        if is_bound and cid:
            conn.execute(
                "UPDATE bound_coupons SET status = 'USED', used_order_id = ? WHERE coupon_id = ?",
                (order_id, cid),
            )
        elif cid:
            conn.execute(
                "INSERT INTO used_inline_coupons (coupon_id, order_id) VALUES (?, ?)",
                (cid, order_id),
            )

        total_disc_ord += disc_ord
        coupon_records.append(
            {
                "coupon_id": cid,
                "bound": is_bound,
                "registered_campaign_id": registered_camp["campaign_id"] if registered_camp is not None else None,
                "campaign_id": camp_id,
                "discount_order_ccy": str(disc_ord),
                "discount_settle": str(disc_settle),
                "platform_disc_settle": str(p_disc),
                "agent_disc_settle": str(a_disc),
                "merchant_disc_settle": str(m_disc),
                "subsidy_used_settle": str(subsidy_needed),
                "allowed_categories": allowed_cats,
            }
        )

    for camp_id, sub_amt in campaign_subsidy_acc.items():
        crow = conn.execute("SELECT budget_cap, budget_used, orders_count FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
        cap = Decimal(crow["budget_cap"])
        used = Decimal(crow["budget_used"])
        if used + sub_amt > cap:
            raise ApiError(
                409,
                "CAMPAIGN_BUDGET_EXHAUSTED",
                f"活动 {camp_id} 剩余预算不足: need={sub_amt}, remaining={cap - used}",
            )
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
            (str(used + sub_amt), int(crow["orders_count"]) + 1, camp_id),
        )
        conn.execute(
            """
            INSERT INTO campaign_usages (campaign_id, order_id, budget_delta, orders_delta, occurred_at, recorded_at, recorded_ms)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            """,
            (camp_id, order_id, str(sub_amt), ordered_iso, rec_iso, rec_ms),
        )

    return total_disc_ord, coupon_records, line_discounts


def restore_coupons_on_before_accept_cancel(
    conn: sqlite3.Connection,
    *,
    coupon_records: list[dict[str, Any]],
    order_id: str,
    can_iso: str,
    rec_iso: str,
    rec_ms: int,
) -> None:
    if not coupon_records:
        return

    camp_return_acc: dict[str, Decimal] = {}
    for rec in coupon_records:
        cid = rec.get("coupon_id")
        if rec.get("bound") and cid:
            conn.execute(
                "UPDATE bound_coupons SET status = 'ISSUED', used_order_id = NULL WHERE coupon_id = ? AND used_order_id = ?",
                (cid, order_id),
            )
        elif cid:
            conn.execute(
                "DELETE FROM used_inline_coupons WHERE coupon_id = ? AND order_id = ?",
                (cid, order_id),
            )

        rcamp_id = rec.get("registered_campaign_id")
        if rcamp_id:
            sub = Decimal(str(rec.get("subsidy_used_settle", "0")))
            camp_return_acc[rcamp_id] = camp_return_acc.get(rcamp_id, Decimal("0")) + sub

    for camp_id, ret_amt in camp_return_acc.items():
        crow = conn.execute("SELECT budget_used, orders_count FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
        if crow is not None:
            new_used = max(Decimal("0"), Decimal(crow["budget_used"]) - ret_amt)
            new_cnt = max(0, int(crow["orders_count"]) - 1)
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
                (str(new_used), new_cnt, camp_id),
            )
            conn.execute(
                """
                INSERT INTO campaign_usages (campaign_id, order_id, budget_delta, orders_delta, occurred_at, recorded_at, recorded_ms)
                VALUES (?, ?, ?, -1, ?, ?, ?)
                """,
                (camp_id, order_id, str(-ret_amt), can_iso, rec_iso, rec_ms),
            )
