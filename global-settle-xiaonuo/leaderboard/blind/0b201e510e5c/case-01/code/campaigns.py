# -*- coding: utf-8 -*-
"""三方联合营销活动预算池、单次核销券绑定、下单并发防超支核销与无责取消退券退预算引擎。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from accounts import infer_currency_decimals
from utils import AppError, fmt_dec, now_iso, parse_iso, quantize_dec, to_dec, to_iso


def upsert_campaign(conn: sqlite3.Connection, payload: dict) -> dict:
    campaign_id = str(payload.get("campaign_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    budget_cap = to_dec(payload.get("budget_cap"), field="budget_cap")
    p_ratio = to_dec(payload.get("platform_ratio", "0"), field="platform_ratio")
    a_ratio = to_dec(payload.get("agent_ratio", "0"), field="agent_ratio")
    m_ratio = to_dec(payload.get("merchant_ratio", "0"), field="merchant_ratio")
    min_ord = to_dec(payload.get("min_order_amount", "0"), field="min_order_amount") or Decimal("0")
    allowed_cats_raw = payload.get("allowed_categories") or []
    allowed_cats = [str(c).strip().upper() for c in allowed_cats_raw if str(c).strip()]
    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    eff_to = to_iso(payload.get("effective_to")) if payload.get("effective_to") else None
    rec_at = to_iso(payload.get("recorded_at")) or eff_from

    if not campaign_id or not country or not currency or budget_cap is None or budget_cap < Decimal("0"):
        raise AppError(400, "INVALID_CAMPAIGN", "Missing or invalid campaign fields")
    if p_ratio is None or a_ratio is None or m_ratio is None:
        raise AppError(400, "INVALID_RATIOS", "Ratios required")
    if p_ratio < 0 or a_ratio < 0 or m_ratio < 0 or (p_ratio + a_ratio + m_ratio) != Decimal("1"):
        raise AppError(400, "INVALID_RATIOS", "platform_ratio + agent_ratio + merchant_ratio must equal 1")

    decimals = infer_currency_decimals(conn, currency)
    cap_str = fmt_dec(budget_cap, decimals)
    min_ord_str = fmt_dec(min_ord, decimals)

    existing = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if existing:
        used = Decimal(existing["budget_used"])
        if budget_cap < used:
            raise AppError(409, "BUDGET_BELOW_USED", f"New budget_cap {budget_cap} < already used {used}")
        conn.execute(
            """
            UPDATE campaigns SET
                country = ?, currency = ?, currency_decimals = ?, budget_cap = ?,
                platform_ratio = ?, agent_ratio = ?, merchant_ratio = ?,
                min_order_amount = ?, allowed_categories_json = ?,
                effective_from = ?, effective_to = ?, recorded_at = ?
            WHERE campaign_id = ?
            """,
            (
                country, currency, decimals, cap_str,
                str(p_ratio), str(a_ratio), str(m_ratio),
                min_ord_str, json.dumps(allowed_cats, ensure_ascii=False),
                eff_from, eff_to, rec_at, campaign_id,
            ),
        )
    else:
        zero_str = fmt_dec(Decimal("0"), decimals)
        conn.execute(
            """
            INSERT INTO campaigns (
                campaign_id, country, currency, currency_decimals,
                budget_cap, budget_used, orders_count,
                platform_ratio, agent_ratio, merchant_ratio,
                min_order_amount, allowed_categories_json,
                effective_from, effective_to, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                campaign_id, country, currency, decimals,
                cap_str, zero_str,
                str(p_ratio), str(a_ratio), str(m_ratio),
                min_ord_str, json.dumps(allowed_cats, ensure_ascii=False),
                eff_from, eff_to, rec_at,
            ),
        )

    return {"ok": True, "campaign_id": campaign_id, "budget_cap": cap_str}


def get_campaign_status(conn: sqlite3.Connection, campaign_id: str, query: dict[str, str]) -> dict:
    as_of = query.get("as_of")
    row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not row:
        raise AppError(404, "CAMPAIGN_NOT_FOUND", f"Campaign not found: {campaign_id}")
    if as_of:
        as_of_dt = parse_iso(as_of)
        rec_dt = parse_iso(row["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            raise AppError(404, "CAMPAIGN_NOT_FOUND_AS_OF", f"Campaign not yet recorded at {as_of}")

    decimals = int(row["currency_decimals"])
    cap = Decimal(row["budget_cap"])

    if not as_of:
        used = Decimal(row["budget_used"])
        orders_cnt = int(row["orders_count"])
    else:
        as_of_dt = parse_iso(as_of)
        usages = conn.execute(
            "SELECT * FROM campaign_usages WHERE campaign_id = ? ORDER BY seq ASC",
            (campaign_id,),
        ).fetchall()
        used = Decimal("0")
        orders_cnt = 0
        for u in usages:
            u_rec = parse_iso(u["recorded_at"])
            if as_of_dt and u_rec and u_rec > as_of_dt:
                continue
            used += Decimal(u["subsidy_delta"])
            orders_cnt += int(u["orders_delta"])

    rem = cap - used
    return {
        "ok": True,
        "campaign_id": campaign_id,
        "currency": row["currency"],
        "budget_cap": fmt_dec(cap, decimals),
        "budget_used": fmt_dec(used, decimals),
        "budget_remaining": fmt_dec(rem, decimals),
        "orders_count": orders_cnt,
    }


def bind_coupon(conn: sqlite3.Connection, payload: dict) -> dict:
    coupon_id = str(payload.get("coupon_id") or "").strip()
    campaign_id = str(payload.get("campaign_id") or "").strip()
    disc = to_dec(payload.get("discount_amount"), field="discount_amount")
    user_id = str(payload.get("user_id") or "").strip()
    expires_at = to_iso(payload.get("expires_at")) if payload.get("expires_at") else None
    rec_at = to_iso(payload.get("recorded_at")) or now_iso()

    if not coupon_id or not campaign_id or disc is None or disc <= Decimal("0"):
        raise AppError(400, "INVALID_COUPON_BIND", "coupon_id, campaign_id, positive discount_amount required")

    camp = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)).fetchone()
    if not camp:
        raise AppError(404, "CAMPAIGN_NOT_FOUND", f"Campaign not found: {campaign_id}")

    decimals = int(camp["currency_decimals"])
    existing = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (coupon_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "coupon_id": coupon_id,
            "campaign_id": existing["campaign_id"],
            "status": existing["status"],
        }

    conn.execute(
        """
        INSERT INTO coupons (coupon_id, campaign_id, discount_amount, user_id, status, expires_at, recorded_at)
        VALUES (?, ?, ?, ?, 'ISSUED', ?, ?)
        """,
        (coupon_id, campaign_id, fmt_dec(disc, decimals), user_id, expires_at, rec_at),
    )
    return {"ok": True, "coupon_id": coupon_id, "campaign_id": campaign_id, "status": "ISSUED"}


def resolve_and_consume_order_coupons(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    lines: list[dict],
    coupons_in: list[dict],
    fx_rate: Decimal,
    settle_ccy: str,
    decimals: int,
    ordered_at: str,
    recorded_at: str,
) -> dict:
    """
    在 BEGIN IMMEDIATE 原子事务内校验并扣减优惠券与营销活动预算池，返回各商品行的优惠分摊结构：
    {
      "total_discount_settle": "20.00",
      "platform_subsidy_settle": "12.00",
      "agent_subsidy_settle": "2.00",
      "merchant_discount_settle": "6.00",
      "line_allocations": {
         "L1": {"total_discount": "20.00", "merchant_discount": "6.00", "platform_subsidy": "12.00", "agent_subsidy": "2.00"}
      },
      "consumed_coupons": [...],
      "campaign_consumptions": [{"campaign_id": ..., "subsidy": ...}]
    }
    """
    if not coupons_in:
        return {
            "total_discount_orig": "0",
            "total_discount_settle": fmt_dec(Decimal("0"), decimals),
            "platform_subsidy_settle": fmt_dec(Decimal("0"), decimals),
            "agent_subsidy_settle": fmt_dec(Decimal("0"), decimals),
            "merchant_discount_settle": fmt_dec(Decimal("0"), decimals),
            "line_allocations": {},
            "consumed_coupons": [],
            "campaign_consumptions": [],
        }

    ordered_dt = parse_iso(ordered_at)
    # 预处理每行原币金额与结算币原价
    line_infos = []
    total_order_orig = Decimal("0")
    for idx, ln in enumerate(lines):
        lid = str(ln.get("line_id") or f"IDX_{idx}")
        cat = str(ln.get("category") or "DEFAULT").strip().upper()
        orig_amt = Decimal(str(ln["unit_price"])) * Decimal(str(ln["qty"]))
        settle_amt = quantize_dec(orig_amt * fx_rate, decimals)
        total_order_orig += orig_amt
        line_infos.append({"line_id": lid, "category": cat, "orig_amt": orig_amt, "settle_amt": settle_amt})

    line_alloc: dict[str, dict[str, Decimal]] = {
        li["line_id"]: {
            "total_discount": Decimal("0"),
            "merchant_discount": Decimal("0"),
            "platform_subsidy": Decimal("0"),
            "agent_subsidy": Decimal("0"),
        }
        for li in line_infos
    }

    total_disc_orig = Decimal("0")
    total_disc_settle = Decimal("0")
    total_plat_sub = Decimal("0")
    total_agent_sub = Decimal("0")
    total_merch_disc = Decimal("0")

    consumed_coupons: list[str] = []
    camp_sub_by_id: dict[str, Decimal] = {}

    for cp in coupons_in:
        if not isinstance(cp, dict):
            raise AppError(400, "INVALID_COUPON", "Coupon item must be object")

        cp_id = str(cp.get("coupon_id") or "").strip() or None
        camp_id = str(cp.get("campaign_id") or "").strip() or None
        bound_row = None

        if cp_id:
            bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (cp_id,)).fetchone()
            if bound_row:
                if bound_row["status"] != "ISSUED":
                    raise AppError(409, "COUPON_ALREADY_USED", f"Coupon {cp_id} status is {bound_row['status']}")
                if bound_row["expires_at"] and ordered_dt:
                    exp_dt = parse_iso(bound_row["expires_at"])
                    if exp_dt and ordered_dt >= exp_dt:
                        raise AppError(409, "COUPON_EXPIRED", f"Coupon {cp_id} expired at {bound_row['expires_at']}")
                if not camp_id:
                    camp_id = bound_row["campaign_id"]

        camp_row = None
        if camp_id:
            camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
            if not camp_row:
                raise AppError(404, "CAMPAIGN_NOT_FOUND", f"Campaign {camp_id} not found")
            if ordered_dt:
                ef_dt = parse_iso(camp_row["effective_from"])
                if ef_dt and ordered_dt < ef_dt:
                    raise AppError(409, "CAMPAIGN_NOT_ACTIVE", f"Campaign {camp_id} not yet effective")
                if camp_row["effective_to"]:
                    et_dt = parse_iso(camp_row["effective_to"])
                    if et_dt and ordered_dt > et_dt:
                        raise AppError(409, "CAMPAIGN_EXPIRED", f"Campaign {camp_id} expired")

        # 解析券面金额（未传 discount_amount 则兼容 amount 或从绑定券继承）
        disc_raw = cp.get("discount_amount")
        if disc_raw is None:
            disc_raw = cp.get("amount")
        if disc_raw is None and bound_row is not None:
            disc_raw = bound_row["discount_amount"]
        disc_orig = to_dec(disc_raw, field="coupon.discount_amount")
        if disc_orig is None or disc_orig < Decimal("0"):
            raise AppError(400, "INVALID_COUPON_AMOUNT", "Invalid coupon discount_amount")

        # 解析三方比例
        p_r_raw = cp.get("platform_ratio")
        a_r_raw = cp.get("agent_ratio")
        m_r_raw = cp.get("merchant_ratio")
        if camp_row is not None:
            p_ratio = to_dec(p_r_raw, field="platform_ratio") if p_r_raw is not None else Decimal(camp_row["platform_ratio"])
            a_ratio = to_dec(a_r_raw, field="agent_ratio") if a_r_raw is not None else Decimal(camp_row["agent_ratio"])
            m_ratio = to_dec(m_r_raw, field="merchant_ratio") if m_r_raw is not None else Decimal(camp_row["merchant_ratio"])
        else:
            p_ratio = to_dec(p_r_raw if p_r_raw is not None else "1.00", field="platform_ratio") or Decimal("0")
            a_ratio = to_dec(a_r_raw if a_r_raw is not None else "0.00", field="agent_ratio") or Decimal("0")
            if m_r_raw is not None:
                m_ratio = to_dec(m_r_raw, field="merchant_ratio") or Decimal("0")
            else:
                m_ratio = Decimal("1") - p_ratio - a_ratio

        if (p_ratio + a_ratio + m_ratio) != Decimal("1"):
            raise AppError(400, "INVALID_COUPON_RATIOS", "Coupon ratios must sum to 1")

        # 解析适用商品品类
        if cp.get("allowed_categories") is not None:
            allowed_cats = [str(c).strip().upper() for c in cp["allowed_categories"] if str(c).strip()]
        elif camp_row is not None:
            allowed_cats = json.loads(camp_row["allowed_categories_json"] or "[]")
        else:
            allowed_cats = []

        # 最低订单门槛校验（按结算币或同币种商品总额校验）
        if camp_row is not None:
            min_ord = Decimal(camp_row["min_order_amount"] or "0")
            total_goods_settle = sum(li["settle_amt"] for li in line_infos)
            if total_goods_settle < min_ord:
                raise AppError(409, "BELOW_MIN_ORDER_AMOUNT", f"Order goods {total_goods_settle} < {min_ord}")

        eligible_lines = [
            li for li in line_infos
            if li["settle_amt"] > Decimal("0") and (not allowed_cats or li["category"] in allowed_cats)
        ]
        if not eligible_lines and disc_orig > Decimal("0"):
            raise AppError(409, "NO_ELIGIBLE_CATEGORY_FOR_COUPON", "No order lines match coupon allowed_categories")

        # 计算本张券结算币总折扣及三方分担（严格尾差闭合）
        cp_disc_settle = quantize_dec(disc_orig * fx_rate, decimals)
        cp_plat = quantize_dec(cp_disc_settle * p_ratio, decimals)
        cp_agent = quantize_dec(cp_disc_settle * a_ratio, decimals)
        cp_merch = cp_disc_settle - cp_plat - cp_agent

        # 累计同一活动在单笔订单内的补贴消耗（平台+代理承担部分计入活动预算）
        if camp_row is not None:
            camp_decimals = int(camp_row["currency_decimals"])
            camp_subsidy = quantize_dec(cp_plat + cp_agent, camp_decimals)
            camp_sub_by_id[camp_id] = camp_sub_by_id.get(camp_id, Decimal("0")) + camp_subsidy

        # 将本券的 total_discount / merchant_discount / platform_subsidy / agent_subsidy 按行原价占比分摊到 eligible_lines
        elig_sum = sum(li["settle_amt"] for li in eligible_lines)
        if elig_sum > Decimal("0") and cp_disc_settle > Decimal("0"):
            rem_tot = cp_disc_settle
            rem_m = cp_merch
            rem_p = cp_plat
            rem_a = cp_agent
            for i, li in enumerate(eligible_lines):
                lid = li["line_id"]
                if i == len(eligible_lines) - 1:
                    d_tot, d_m, d_p, d_a = rem_tot, rem_m, rem_p, rem_a
                else:
                    w = li["settle_amt"] / elig_sum
                    d_tot = quantize_dec(cp_disc_settle * w, decimals)
                    d_m = quantize_dec(cp_merch * w, decimals)
                    d_p = quantize_dec(cp_plat * w, decimals)
                    d_a = d_tot - d_m - d_p
                    rem_tot -= d_tot
                    rem_m -= d_m
                    rem_p -= d_p
                    rem_a -= d_a
                line_alloc[lid]["total_discount"] += d_tot
                line_alloc[lid]["merchant_discount"] += d_m
                line_alloc[lid]["platform_subsidy"] += d_p
                line_alloc[lid]["agent_subsidy"] += d_a

        if bound_row is not None and cp_id:
            if cp_id in consumed_coupons:
                raise AppError(409, "DUPLICATE_COUPON_IN_ORDER", f"Coupon {cp_id} used twice in same order")
            consumed_coupons.append(cp_id)

        total_disc_orig += disc_orig
        total_disc_settle += cp_disc_settle
        total_plat_sub += cp_plat
        total_agent_sub += cp_agent
        total_merch_disc += cp_merch

    # 统一执行活动池预算硬上限扣减（防并发超扣！）
    campaign_consumptions = []
    for cid, sub_amt in camp_sub_by_id.items():
        crow = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (cid,)).fetchone()
        c_dec = int(crow["currency_decimals"])
        cap = Decimal(crow["budget_cap"])
        used = Decimal(crow["budget_used"])
        if used + sub_amt > cap:
            raise AppError(
                409,
                "CAMPAIGN_BUDGET_EXCEEDED",
                f"Campaign {cid} remaining budget {cap - used} insufficient for subsidy {sub_amt}",
            )
        new_used = used + sub_amt
        new_cnt = int(crow["orders_count"]) + 1
        conn.execute(
            "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
            (fmt_dec(new_used, c_dec), new_cnt, cid),
        )
        conn.execute(
            """
            INSERT INTO campaign_usages (campaign_id, order_id, coupon_id, subsidy_delta, orders_delta, occurred_at, recorded_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (cid, order_id, ",".join(consumed_coupons) or None, fmt_dec(sub_amt, c_dec), ordered_at, recorded_at),
        )
        campaign_consumptions.append({"campaign_id": cid, "subsidy": fmt_dec(sub_amt, c_dec)})

    # 标记绑定单次券为 USED
    for cp_id in consumed_coupons:
        conn.execute(
            "UPDATE coupons SET status = 'USED', used_order_id = ?, used_recorded_at = ? WHERE coupon_id = ?",
            (order_id, recorded_at, cp_id),
        )

    ser_line_alloc = {
        lid: {k: fmt_dec(v, decimals) for k, v in vals.items()}
        for lid, vals in line_alloc.items()
    }
    return {
        "total_discount_orig": str(total_disc_orig),
        "total_discount_settle": fmt_dec(total_disc_settle, decimals),
        "platform_subsidy_settle": fmt_dec(total_plat_sub, decimals),
        "agent_subsidy_settle": fmt_dec(total_agent_sub, decimals),
        "merchant_discount_settle": fmt_dec(total_merch_disc, decimals),
        "line_allocations": ser_line_alloc,
        "consumed_coupons": consumed_coupons,
        "campaign_consumptions": campaign_consumptions,
    }


def refund_order_coupons_on_void_cancel(
    conn: sqlite3.Connection,
    order_id: str,
    coupon_alloc: dict,
    occurred_at: str,
    recorded_at: str,
) -> None:
    """当订单在 BEFORE_ACCEPT（或平台全责全额退回）无责取消时，退回单次绑定券可用状态并退还活动预算池！"""
    if not coupon_alloc:
        return
    for cp_id in coupon_alloc.get("consumed_coupons") or []:
        conn.execute(
            "UPDATE coupons SET status = 'ISSUED', used_order_id = NULL, used_recorded_at = NULL WHERE coupon_id = ? AND used_order_id = ?",
            (cp_id, order_id),
        )
    for item in coupon_alloc.get("campaign_consumptions") or []:
        cid = item["campaign_id"]
        sub_amt = Decimal(item["subsidy"])
        crow = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (cid,)).fetchone()
        if crow:
            c_dec = int(crow["currency_decimals"])
            new_used = max(Decimal("0"), Decimal(crow["budget_used"]) - sub_amt)
            new_cnt = max(0, int(crow["orders_count"]) - 1)
            conn.execute(
                "UPDATE campaigns SET budget_used = ?, orders_count = ? WHERE campaign_id = ?",
                (fmt_dec(new_used, c_dec), new_cnt, cid),
            )
            conn.execute(
                """
                INSERT INTO campaign_usages (campaign_id, order_id, coupon_id, subsidy_delta, orders_delta, occurred_at, recorded_at)
                VALUES (?, ?, NULL, ?, -1, ?, ?)
                """,
                (cid, order_id, fmt_dec(-sub_amt, c_dec), occurred_at, recorded_at),
            )
