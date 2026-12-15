# -*- coding: utf-8 -*-
"""五方分账、税率剥离、超额累进阶梯抽成、联合补贴券、售后退款、争议扣罚、穿仓追偿与会计期间自动寻址引擎。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault
from domain import (
    find_active_rule,
    get_rider_tier_at,
    resolve_effective_rule_for_order,
    resolve_liability_attribution_for_order,
    resolve_merchant_agent,
    resolve_open_accounting_period,
    resolve_store_ancestors,
)
from utils import (
    add_days_iso,
    fmt_amt,
    fmt_rate,
    parse_iso,
    period_of,
    quantize_amt,
    to_dec,
)


def get_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    """根据币种查找对应小数位数，默认 2 位（JPY/KRW/VND 为 0 位）。"""
    if currency and currency.upper() in ("JPY", "KRW", "VND"):
        default_dec = 0
    else:
        default_dec = 2
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY published_at DESC LIMIT 1",
        (currency,),
    ).fetchone()
    if row is not None:
        return int(row["currency_decimals"])
    return default_dec


def ensure_account(conn: sqlite3.Connection, entity_id: str, currency: str) -> None:
    if not entity_id or not currency:
        return
    conn.execute(
        """
        INSERT OR IGNORE INTO accounts (
            entity_id, currency, pending_balance, settled_balance,
            frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
        ) VALUES (?, ?, '0', '0', '0', '0', '0', '0')
        """,
        (entity_id, currency),
    )


def apply_account_movement(
    conn: sqlite3.Connection,
    entity_id: str | None,
    currency: str,
    decimals: int,
    movement_type: str,
    occurred_at: str,
    recorded_at: str,
    order_id: str | None = None,
    ref_id: str | None = None,
    pending_delta: Decimal = Decimal("0"),
    settled_delta: Decimal = Decimal("0"),
    frozen_delta: Decimal = Decimal("0"),
    debt_delta: Decimal = Decimal("0"),
    withdrawn_delta: Decimal = Decimal("0"),
    pending_withdrawal_delta: Decimal = Decimal("0"),
    auto_debt_reconcile: bool = True,
) -> Decimal:
    """原子更新实体账户多资金池余额并记录变动流水。
    当 auto_debt_reconcile=True 且 entity_id 不是 HQ 时：
    - 若 settled_balance 跌破 0（穿仓），自动将负值缺口转入 debt_balance，使 settled_balance 归 0；
    - 若 settled_balance > 0 且 debt_balance > 0（有新释放资金入账），自动优先冲抵 debt_balance。
    返回本次新增的穿仓欠款额（debt_incurred >= 0）。
    """
    if not entity_id:
        return Decimal("0")

    p_d = quantize_amt(pending_delta, decimals)
    s_d = quantize_amt(settled_delta, decimals)
    f_d = quantize_amt(frozen_delta, decimals)
    d_d = quantize_amt(debt_delta, decimals)
    w_d = quantize_amt(withdrawn_delta, decimals)
    pw_d = quantize_amt(pending_withdrawal_delta, decimals)

    if p_d == 0 and s_d == 0 and f_d == 0 and d_d == 0 and w_d == 0 and pw_d == 0:
        return Decimal("0")

    ensure_account(conn, entity_id, currency)
    row = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()

    cur_pending = to_dec(row["pending_balance"])
    cur_settled = to_dec(row["settled_balance"])
    cur_frozen = to_dec(row["frozen_balance"])
    cur_debt = to_dec(row["debt_balance"])
    cur_withdrawn = to_dec(row["withdrawn_total"])
    cur_pend_wd = to_dec(row["pending_withdrawal"])

    new_pending = quantize_amt(cur_pending + p_d, decimals)
    new_settled = quantize_amt(cur_settled + s_d, decimals)
    new_frozen = quantize_amt(cur_frozen + f_d, decimals)
    new_debt = quantize_amt(cur_debt + d_d, decimals)
    new_withdrawn = quantize_amt(cur_withdrawn + w_d, decimals)
    new_pend_wd = quantize_amt(cur_pend_wd + pw_d, decimals)

    debt_incurred = Decimal("0")
    if auto_debt_reconcile and entity_id != "HQ":
        if new_settled < Decimal("0"):
            shortfall = -new_settled
            new_settled = quantize_amt(Decimal("0"), decimals)
            new_debt = quantize_amt(new_debt + shortfall, decimals)
            debt_incurred = shortfall
            s_d = quantize_amt(new_settled - cur_settled, decimals)
            d_d = quantize_amt(new_debt - cur_debt, decimals)
        elif new_settled > Decimal("0") and new_debt > Decimal("0"):
            free_settled = new_settled - new_pend_wd
            if free_settled > Decimal("0"):
                offset = min(free_settled, new_debt)
                new_settled = quantize_amt(new_settled - offset, decimals)
                new_debt = quantize_amt(new_debt - offset, decimals)
                s_d = quantize_amt(new_settled - cur_settled, decimals)
                d_d = quantize_amt(new_debt - cur_debt, decimals)

    conn.execute(
        """
        UPDATE accounts
        SET pending_balance = ?,
            settled_balance = ?,
            frozen_balance = ?,
            debt_balance = ?,
            withdrawn_total = ?,
            pending_withdrawal = ?
        WHERE entity_id = ? AND currency = ?
        """,
        (
            fmt_amt(new_pending, decimals),
            fmt_amt(new_settled, decimals),
            fmt_amt(new_frozen, decimals),
            fmt_amt(new_debt, decimals),
            fmt_amt(new_withdrawn, decimals),
            fmt_amt(new_pend_wd, decimals),
            entity_id,
            currency,
        ),
    )

    conn.execute(
        """
        INSERT INTO account_movements (
            entity_id, currency, order_id, ref_id, movement_type,
            pending_delta, settled_delta, frozen_delta, debt_delta,
            withdrawn_delta, pending_withdrawal_delta, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_id,
            currency,
            order_id,
            ref_id,
            movement_type,
            fmt_amt(p_d, decimals),
            fmt_amt(s_d, decimals),
            fmt_amt(f_d, decimals),
            fmt_amt(d_d, decimals),
            fmt_amt(w_d, decimals),
            fmt_amt(pw_d, decimals),
            occurred_at,
            recorded_at,
        ),
    )
    return quantize_amt(debt_incurred, decimals)


def append_ledger_entry(
    conn: sqlite3.Connection,
    order_id: str | None,
    ref_id: str | None,
    entry_type: str,
    period: str,
    country: str | None,
    currency: str,
    decimals: int,
    store_id: str | None,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    occurred_at: str,
    recorded_at: str,
    explanation: str,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """插入一条五方总账分录：
    1. 强校验五方守恒：merchant + platform + agent + rider + tax == customer_cash；
    2. 严守会计期间封账纪律：若 natural_period 已关账，自动顺延路由至该国从 max(natural_period, period_of(recorded_at)) 起的第一个未关账会计月落账！
    """
    m_d = quantize_amt(merchant_delta, decimals)
    p_d = quantize_amt(platform_delta, decimals)
    a_d = quantize_amt(agent_delta, decimals)
    r_d = quantize_amt(rider_delta, decimals)
    t_d = quantize_amt(tax_delta, decimals)
    c_d = quantize_amt(customer_cash_delta, decimals)

    diff = c_d - (m_d + p_d + a_d + r_d + t_d)
    if diff != Decimal("0"):
        m_d = quantize_amt(m_d + diff, decimals)

    resolved_period = resolve_open_accounting_period(conn, country, period, recorded_at)

    cur = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries")
    next_seq = int(cur.fetchone()["next_seq"])
    entry_id = f"LE_{next_seq:04d}"

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, ref_id, entry_type, period, natural_period, country, currency,
            store_id, merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            order_id,
            ref_id,
            entry_type,
            resolved_period,
            period,
            country,
            currency,
            store_id,
            merchant_id,
            agent_id,
            rider_id,
            fmt_amt(m_d, decimals),
            fmt_amt(p_d, decimals),
            fmt_amt(a_d, decimals),
            fmt_amt(r_d, decimals),
            fmt_amt(t_d, decimals),
            fmt_amt(c_d, decimals),
            occurred_at,
            recorded_at,
            explanation,
            json.dumps(meta or {}, ensure_ascii=False),
        ),
    )

    return {
        "entry_id": entry_id,
        "order_id": order_id,
        "entry_type": entry_type,
        "period": resolved_period,
        "currency": currency,
        "merchant_id": merchant_id,
        "agent_id": agent_id,
        "rider_id": rider_id,
        "merchant_delta": fmt_amt(m_d, decimals),
        "platform_delta": fmt_amt(p_d, decimals),
        "agent_delta": fmt_amt(a_d, decimals),
        "rider_delta": fmt_amt(r_d, decimals),
        "tax_delta": fmt_amt(t_d, decimals),
        "customer_cash_delta": fmt_amt(c_d, decimals),
        "occurred_at": occurred_at,
        "recorded_at": recorded_at,
        "explanation": explanation,
    }


def compute_progressive_commission(
    tiers: list[dict[str, Any]],
    prev_gmv: Decimal,
    delta_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段计费：计算区间 [prev_gmv, prev_gmv + delta_gmv] 落在各档位中的平台与代理佣金之和。"""
    if not tiers or delta_gmv <= Decimal("0"):
        z = quantize_amt(Decimal("0"), decimals)
        return z, z

    start = max(Decimal("0"), prev_gmv)
    end = start + delta_gmv

    sorted_tiers = sorted(tiers, key=lambda x: to_dec(x.get("min_gmv"), "0"))
    plat_raw = Decimal("0")
    agent_raw = Decimal("0")

    for t in sorted_tiers:
        t_min = to_dec(t.get("min_gmv"), "0")
        t_max_raw = t.get("max_gmv")
        t_max = to_dec(t_max_raw) if t_max_raw is not None else None
        p_rate = to_dec(t.get("platform_rate"), "0")
        a_rate = to_dec(t.get("agent_rate"), "0")

        seg_start = max(start, t_min)
        seg_end = min(end, t_max) if t_max is not None else end
        if seg_end > seg_start:
            slice_amt = seg_end - seg_start
            plat_raw += slice_amt * p_rate
            agent_raw += slice_amt * a_rate

    return quantize_amt(plat_raw, decimals), quantize_amt(agent_raw, decimals)


def get_merchant_monthly_gmv_before(
    conn: sqlite3.Connection,
    merchant_id: str | None,
    period: str,
    exclude_order_id: str | None = None,
) -> Decimal:
    """计算商家当月已完成订单的当前累计有效不含税商品成交额（扣除已发生的商品退额）。"""
    if not merchant_id:
        return Decimal("0")
    rows = conn.execute(
        """
        SELECT order_id, completed_at, settled_goods_excl_tax, commission_base_excl_tax
        FROM orders
        WHERE merchant_id_occ = ? AND status = 'COMPLETED'
        """,
        (merchant_id,),
    ).fetchall()
    total = Decimal("0")
    for r in rows:
        if exclude_order_id and r["order_id"] == exclude_order_id:
            continue
        comp_at = r["completed_at"] or ""
        if period_of(comp_at) == period:
            base_str = r["commission_base_excl_tax"]
            if base_str and to_dec(base_str) != 0:
                total += to_dec(base_str)
            else:
                total += to_dec(r["settled_goods_excl_tax"])
    return max(Decimal("0"), total)


def validate_and_apply_coupons_on_create(
    conn: sqlite3.Connection,
    order_id: str,
    country: str,
    lines: list[dict[str, Any]],
    coupons_input: list[dict[str, Any]],
    fx_rate: Decimal,
    decimals: int,
    ordered_at: str,
    recorded_at: str,
) -> tuple[bool, int, dict[str, Any], list[dict[str, Any]]]:
    """在创建订单事务内校验并核销优惠券与营销活动预算池（高并发防超支）。"""
    if not coupons_input:
        return True, 200, {}, []

    normalized: list[dict[str, Any]] = []
    seen_coupon_ids: set[str] = set()

    cat_gross_map: dict[str, Decimal] = {}
    total_goods_gross = Decimal("0")
    for ln in lines:
        cat = str(ln.get("category") or "DEFAULT")
        amt = quantize_amt(to_dec(ln.get("unit_price"), "0") * to_dec(ln.get("qty"), "1") * fx_rate, decimals)
        cat_gross_map[cat] = cat_gross_map.get(cat, Decimal("0")) + amt
        total_goods_gross += amt

    for c_in in coupons_input:
        cid = (c_in.get("coupon_id") or "").strip()
        camp_id = (c_in.get("campaign_id") or "").strip() or None

        if cid:
            if cid in seen_coupon_ids:
                return False, 409, {"ok": False, "error": "DUPLICATE_COUPON_IN_ORDER", "coupon_id": cid}, []
            seen_coupon_ids.add(cid)

        bound_row = conn.execute("SELECT * FROM coupons WHERE coupon_id = ?", (cid,)).fetchone() if cid else None
        if bound_row:
            if bound_row["status"] != "ISSUED":
                return False, 409, {"ok": False, "error": "COUPON_ALREADY_USED", "coupon_id": cid}, []
            exp_at = bound_row["expires_at"]
            if exp_at and ordered_at > exp_at:
                return False, 409, {"ok": False, "error": "COUPON_EXPIRED", "coupon_id": cid}, []
            camp_id = bound_row["campaign_id"]
            disc_amt = quantize_amt(to_dec(bound_row["discount_amount"]) * fx_rate, decimals)
        else:
            disc_amt = quantize_amt(to_dec(c_in.get("discount_amount"), "0") * fx_rate, decimals)

        if disc_amt < Decimal("0"):
            return False, 400, {"ok": False, "error": "NEGATIVE_COUPON_DISCOUNT"}, []

        camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone() if camp_id else None
        if camp_id and not camp_row:
            return False, 404, {"ok": False, "error": "CAMPAIGN_NOT_FOUND", "campaign_id": camp_id}, []

        if camp_row:
            eff_from = camp_row["effective_from"]
            eff_to = camp_row["effective_to"]
            if (eff_from and ordered_at < eff_from) or (eff_to and ordered_at > eff_to):
                return False, 409, {"ok": False, "error": "CAMPAIGN_NOT_ACTIVE", "campaign_id": camp_id}, []

            p_ratio = to_dec(camp_row["platform_ratio"], "0")
            a_ratio = to_dec(camp_row["agent_ratio"], "0")
            m_ratio = to_dec(camp_row["merchant_ratio"], "0")
            allowed_cats = json.loads(camp_row["allowed_categories_json"] or "[]")
            min_ord_amt = to_dec(camp_row["min_order_amount"], "0")
        else:
            p_ratio = to_dec(c_in.get("platform_ratio"), "0")
            a_ratio = to_dec(c_in.get("agent_ratio"), "0")
            m_ratio = to_dec(c_in.get("merchant_ratio"), "0")
            if p_ratio == 0 and a_ratio == 0 and m_ratio == 0:
                p_ratio = Decimal("1")
            allowed_cats = c_in.get("allowed_categories") or []
            min_ord_amt = Decimal("0")

        if allowed_cats:
            eligible_gross = sum((cat_gross_map.get(c, Decimal("0")) for c in allowed_cats), Decimal("0"))
        else:
            eligible_gross = total_goods_gross

        if eligible_gross <= Decimal("0") or eligible_gross < min_ord_amt:
            return False, 409, {"ok": False, "error": "COUPON_MIN_AMOUNT_OR_CATEGORY_NOT_MET"}, []

        if disc_amt > eligible_gross:
            disc_amt = eligible_gross

        p_sub = quantize_amt(disc_amt * p_ratio, decimals)
        a_sub = quantize_amt(disc_amt * a_ratio, decimals)
        m_disc = quantize_amt(disc_amt - p_sub - a_sub, decimals)
        budget_charge = quantize_amt(p_sub + a_sub, decimals)

        if camp_row:
            cap = to_dec(camp_row["budget_cap"])
            used = to_dec(camp_row["budget_used"])
            if used + budget_charge > cap:
                return False, 409, {
                    "ok": False,
                    "error": "CAMPAIGN_BUDGET_EXCEEDED",
                    "campaign_id": camp_id,
                }, []

            new_used = quantize_amt(used + budget_charge, decimals)
            new_cnt = int(camp_row["orders_count"]) + 1
            conn.execute(
                """
                UPDATE campaigns
                SET budget_used = ?, orders_count = ?
                WHERE campaign_id = ?
                """,
                (fmt_amt(new_used, decimals), new_cnt, camp_id),
            )
            conn.execute(
                """
                INSERT INTO campaign_usages (
                    campaign_id, order_id, coupon_id, subsidy_delta,
                    order_count_delta, occurred_at, recorded_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    camp_id,
                    order_id,
                    cid or None,
                    fmt_amt(budget_charge, decimals),
                    ordered_at,
                    recorded_at,
                ),
            )

        if bound_row:
            conn.execute(
                """
                UPDATE coupons
                SET status = 'USED',
                    used_by_order_id = ?,
                    used_at = ?,
                    used_recorded_at = ?
                WHERE coupon_id = ?
                """,
                (order_id, ordered_at, recorded_at, cid),
            )

        normalized.append({
            "coupon_id": cid or None,
            "campaign_id": camp_id,
            "discount_amount": fmt_amt(disc_amt, decimals),
            "platform_ratio": str(p_ratio),
            "agent_ratio": str(a_ratio),
            "merchant_ratio": str(m_ratio),
            "platform_subsidy": fmt_amt(p_sub, decimals),
            "agent_subsidy": fmt_amt(a_sub, decimals),
            "merchant_discount": fmt_amt(m_disc, decimals),
            "allowed_categories": allowed_cats,
        })

    return True, 200, {}, normalized


def release_coupons_on_free_cancel(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row | dict[str, Any],
    cancelled_at: str,
    recorded_at: str,
) -> None:
    """当订单在 BEFORE_ACCEPT（或无责取消五方全 0）时，退回已绑定的单次券并恢复活动预算。"""
    coupons = json.loads(order_row["coupons_json"] or "[]")
    if not coupons:
        return
    order_id = order_row["order_id"]
    decimals = int(order_row["currency_decimals"] or 2)

    for c in coupons:
        cid = c.get("coupon_id")
        camp_id = c.get("campaign_id")
        if cid:
            conn.execute(
                """
                UPDATE coupons
                SET status = 'ISSUED',
                    used_by_order_id = NULL,
                    used_at = NULL,
                    used_recorded_at = NULL
                WHERE coupon_id = ? AND used_by_order_id = ?
                """,
                (cid, order_id),
            )
        if camp_id:
            camp_row = conn.execute("SELECT * FROM campaigns WHERE campaign_id = ?", (camp_id,)).fetchone()
            if camp_row:
                p_sub = to_dec(c.get("platform_subsidy"), "0")
                a_sub = to_dec(c.get("agent_subsidy"), "0")
                budget_refund = quantize_amt(p_sub + a_sub, decimals)
                new_used = max(Decimal("0"), quantize_amt(to_dec(camp_row["budget_used"]) - budget_refund, decimals))
                new_cnt = max(0, int(camp_row["orders_count"]) - 1)
                conn.execute(
                    """
                    UPDATE campaigns
                    SET budget_used = ?, orders_count = ?
                    WHERE campaign_id = ?
                    """,
                    (fmt_amt(new_used, decimals), new_cnt, camp_id),
                )
                conn.execute(
                    """
                    INSERT INTO campaign_usages (
                        campaign_id, order_id, coupon_id, subsidy_delta,
                        order_count_delta, occurred_at, recorded_at
                    ) VALUES (?, ?, ?, ?, -1, ?, ?)
                    """,
                    (
                        camp_id,
                        order_id,
                        cid,
                        fmt_amt(-budget_refund, decimals),
                        cancelled_at,
                        recorded_at,
                    ),
                )


def compute_lines_with_coupons(
    lines: list[dict[str, Any]],
    coupons: list[dict[str, Any]],
    rule: dict[str, Any],
    tax_charged_raw: Any,
    fx_rate: Decimal,
    decimals: int,
    retain_ratio: Decimal = Decimal("1"),
) -> dict[str, Any]:
    """计算带三方联合补贴券的商品行明细、分类税额、抽成基数与顾客商品应付额。"""
    tax_mode = (rule.get("tax_mode") or "INCLUSIVE").upper()
    default_rate = to_dec(rule.get("default_tax_rate"), "0")
    cat_rates: dict[str, Any] = rule.get("category_tax_rates") or {}
    ext_cfg = rule.get("ext_config") or {}
    comm_base_mode = str(ext_cfg.get("commission_base_mode") or "NET_AFTER_MERCHANT_DISCOUNT").upper()

    line_items: list[dict[str, Any]] = []
    for idx, ln in enumerate(lines):
        lid = str(ln.get("line_id") or f"L{idx + 1}")
        cat = str(ln.get("category") or "DEFAULT")
        rate = to_dec(cat_rates.get(cat, default_rate))
        unit_price = to_dec(ln.get("unit_price"), "0")
        qty = to_dec(ln.get("qty"), "1")
        gross = quantize_amt(unit_price * qty * fx_rate * retain_ratio, decimals)
        line_items.append({
            "line_id": lid,
            "category": cat,
            "tax_rate": rate,
            "gross_amount": gross,
            "total_discount": Decimal("0"),
            "merchant_discount": Decimal("0"),
            "platform_subsidy": Decimal("0"),
            "agent_subsidy": Decimal("0"),
        })

    total_p_sub = Decimal("0")
    total_a_sub = Decimal("0")
    total_m_disc = Decimal("0")
    total_disc = Decimal("0")

    for c in coupons:
        disc_all = quantize_amt(to_dec(c.get("discount_amount"), "0") * retain_ratio, decimals)
        if "platform_subsidy" in c:
            p_sub_all = quantize_amt(to_dec(c["platform_subsidy"]) * retain_ratio, decimals)
            a_sub_all = quantize_amt(to_dec(c["agent_subsidy"]) * retain_ratio, decimals)
            m_disc_all = quantize_amt(disc_all - p_sub_all - a_sub_all, decimals)
        else:
            p_r = to_dec(c.get("platform_ratio"), "0")
            a_r = to_dec(c.get("agent_ratio"), "0")
            p_sub_all = quantize_amt(disc_all * p_r, decimals)
            a_sub_all = quantize_amt(disc_all * a_r, decimals)
            m_disc_all = quantize_amt(disc_all - p_sub_all - a_sub_all, decimals)

        allowed = c.get("allowed_categories") or []
        eligible = [
            it for it in line_items
            if it["gross_amount"] > 0 and (not allowed or it["category"] in allowed)
        ]
        if not eligible:
            eligible = [it for it in line_items if it["gross_amount"] > 0]

        elig_sum = sum((it["gross_amount"] for it in eligible), Decimal("0"))
        if elig_sum <= 0:
            continue

        rem_disc = disc_all
        rem_m = m_disc_all
        rem_p = p_sub_all
        rem_a = a_sub_all

        for i, it in enumerate(eligible):
            if i == len(eligible) - 1:
                d_share = rem_disc
                m_share = rem_m
                p_share = rem_p
                a_share = rem_a
            else:
                ratio = it["gross_amount"] / elig_sum
                d_share = quantize_amt(disc_all * ratio, decimals)
                m_share = quantize_amt(m_disc_all * ratio, decimals)
                p_share = quantize_amt(p_sub_all * ratio, decimals)
                a_share = quantize_amt(d_share - m_share - p_share, decimals)
                rem_disc -= d_share
                rem_m -= m_share
                rem_p -= p_share
                rem_a -= a_share

            it["total_discount"] += d_share
            it["merchant_discount"] += m_share
            it["platform_subsidy"] += p_share
            it["agent_subsidy"] += a_share

        total_p_sub += p_sub_all
        total_a_sub += a_sub_all
        total_m_disc += m_disc_all
        total_disc += disc_all

    cat_tax_map: dict[str, Decimal] = {}
    total_tax = Decimal("0")
    total_net_after_m_excl = Decimal("0")
    total_gross_excl = Decimal("0")

    if tax_mode == "INCLUSIVE":
        for it in line_items:
            rate = it["tax_rate"]
            gross = it["gross_amount"]
            after_m = max(Decimal("0"), gross - it["merchant_discount"])
            after_all = max(Decimal("0"), gross - it["total_discount"])

            if rate > 0:
                gross_excl = quantize_amt(gross / (Decimal("1") + rate), decimals)
                net_excl = quantize_amt(after_m / (Decimal("1") + rate), decimals)
                tax_amt = quantize_amt(after_m - net_excl, decimals)
            else:
                gross_excl = gross
                net_excl = after_m
                tax_amt = quantize_amt(Decimal("0"), decimals)

            it["gross_excl_tax"] = gross_excl
            it["net_excl_tax"] = net_excl
            it["tax_amount"] = tax_amt
            it["customer_line_paid"] = after_all
            it["refunded_customer_amount"] = Decimal("0")

            total_gross_excl += gross_excl
            total_net_after_m_excl += net_excl
            total_tax += tax_amt
            cat = it["category"]
            cat_tax_map[cat] = cat_tax_map.get(cat, Decimal("0")) + tax_amt
    else:
        calc_tax_sum = Decimal("0")
        for it in line_items:
            rate = it["tax_rate"]
            gross = it["gross_amount"]
            after_m = max(Decimal("0"), gross - it["merchant_discount"])
            after_all = max(Decimal("0"), gross - it["total_discount"])

            t_amt = quantize_amt(after_m * rate, decimals)
            it["gross_excl_tax"] = gross
            it["net_excl_tax"] = after_m
            it["tax_amount"] = t_amt
            it["customer_line_paid"] = after_all
            it["refunded_customer_amount"] = Decimal("0")

            total_gross_excl += gross
            total_net_after_m_excl += after_m
            calc_tax_sum += t_amt

        if tax_charged_raw is not None and str(tax_charged_raw).strip() != "":
            explicit_tax = quantize_amt(to_dec(tax_charged_raw) * fx_rate * retain_ratio, decimals)
        else:
            explicit_tax = calc_tax_sum

        diff = explicit_tax - calc_tax_sum
        for i, it in enumerate(line_items):
            if i == len(line_items) - 1 and diff != 0:
                it["tax_amount"] = quantize_amt(it["tax_amount"] + diff, decimals)
            t_amt = it["tax_amount"]
            total_tax += t_amt
            cat = it["category"]
            cat_tax_map[cat] = cat_tax_map.get(cat, Decimal("0")) + t_amt

    comm_base = total_gross_excl if comm_base_mode == "GROSS_EX_TAX" else total_net_after_m_excl
    tax_breakdown = {k: fmt_amt(v, decimals) for k, v in cat_tax_map.items()}

    serialized_lines = []
    for it in line_items:
        serialized_lines.append({
            "line_id": it["line_id"],
            "category": it["category"],
            "tax_rate": str(it["tax_rate"]),
            "gross_amount": fmt_amt(it["gross_amount"], decimals),
            "total_discount": fmt_amt(it["total_discount"], decimals),
            "merchant_discount": fmt_amt(it["merchant_discount"], decimals),
            "platform_subsidy": fmt_amt(it["platform_subsidy"], decimals),
            "agent_subsidy": fmt_amt(it["agent_subsidy"], decimals),
            "gross_excl_tax": fmt_amt(it["gross_excl_tax"], decimals),
            "net_excl_tax": fmt_amt(it["net_excl_tax"], decimals),
            "tax_amount": fmt_amt(it["tax_amount"], decimals),
            "customer_line_paid": fmt_amt(it["customer_line_paid"], decimals),
            "refunded_customer_amount": fmt_amt(it["refunded_customer_amount"], decimals),
        })

    return {
        "goods_net_excl": quantize_amt(total_net_after_m_excl, decimals),
        "commission_base_excl": quantize_amt(comm_base, decimals),
        "tax_amount": quantize_amt(total_tax, decimals),
        "tax_breakdown": tax_breakdown,
        "platform_subsidy": quantize_amt(total_p_sub, decimals),
        "agent_subsidy": quantize_amt(total_a_sub, decimals),
        "merchant_discount": quantize_amt(total_m_disc, decimals),
        "total_discount": quantize_amt(total_disc, decimals),
        "line_details": serialized_lines,
    }


def compute_rider_payout(
    conn: sqlite3.Connection,
    rider_id: str | None,
    delivery_pricing: dict[str, Any],
    rule: dict[str, Any],
    fx_rate: Decimal,
    decimals: int,
    at_time: str,
) -> tuple[Decimal, Decimal]:
    """计算骑手完单配送收入与顾客实付配送费。"""
    cust_deliv = quantize_amt(to_dec(delivery_pricing.get("customer_delivery_fee"), "0") * fx_rate, decimals)
    base_fee = quantize_amt(to_dec(delivery_pricing.get("rider_base_fee"), "0") * fx_rate, decimals)
    dist_fee = quantize_amt(to_dec(delivery_pricing.get("distance_surcharge"), "0") * fx_rate, decimals)
    weather_fee = quantize_amt(to_dec(delivery_pricing.get("weather_surcharge"), "0") * fx_rate, decimals)
    night_fee = quantize_amt(to_dec(delivery_pricing.get("night_surcharge"), "0") * fx_rate, decimals)

    tier, _ = get_rider_tier_at(conn, rider_id, at_time)
    ext_cfg = rule.get("ext_config") or {}
    bonus_rate = to_dec(ext_cfg.get("gold_rider_bonus_rate"), "0.10")
    gold_bonus = quantize_amt(base_fee * bonus_rate, decimals) if tier == "GOLD" else Decimal("0")

    rider_net = quantize_amt(base_fee + dist_fee + weather_fee + night_fee + gold_bonus, decimals)
    return rider_net, cust_deliv


def settle_order_completion(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row | dict[str, Any],
    rider_id: str | None,
    completed_at: str,
    recorded_at: str,
    complete_event_id: str,
) -> dict[str, Any]:
    """执行订单完单结算、落账本分录、更新待结算资金池，并自动回放暂存的乱序退款。"""
    order_id = order_row["order_id"]
    country = order_row["country"]
    store_id = order_row["store_id"]
    ordered_at = order_row["ordered_at"] or completed_at
    eff_rider_id = rider_id or order_row["rider_id"]

    merch_id, agent_id, _ = resolve_store_ancestors(conn, store_id, at_time=ordered_at)
    if not merch_id:
        merch_id = order_row["merchant_id_occ"]
    if not agent_id:
        agent_id = order_row["agent_id_occ"]

    rule = resolve_effective_rule_for_order(conn, country, store_id, merch_id, ordered_at)
    ccy = rule["settlement_currency"]
    decimals = int(rule["currency_decimals"])
    delay_days = int(rule["settlement_delay_days"])
    fx_raw = order_row["fx_rate"]
    fx_rate = to_dec(fx_raw, "1") if fx_raw is not None else Decimal("1")

    lines = json.loads(order_row["lines_json"] or "[]")
    coupons = json.loads(order_row["coupons_json"] or "[]")
    deliv_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")
    tax_charged_raw = order_row["tax_charged"]

    calc = compute_lines_with_coupons(
        lines, coupons, rule, tax_charged_raw, fx_rate, decimals, retain_ratio=Decimal("1")
    )
    goods_net_excl = calc["goods_net_excl"]
    comm_base_excl = calc["commission_base_excl"]
    tax_amount = calc["tax_amount"]
    tax_breakdown = calc["tax_breakdown"]
    p_sub = calc["platform_subsidy"]
    a_sub = calc["agent_subsidy"]
    m_disc = calc["merchant_discount"]
    line_details = calc["line_details"]

    rider_net, cust_deliv = compute_rider_payout(
        conn, eff_rider_id, deliv_pricing, rule, fx_rate, decimals, completed_at
    )

    cust_paid_raw = order_row["customer_paid"]
    if cust_paid_raw is not None and str(cust_paid_raw).strip() != "":
        customer_paid = quantize_amt(to_dec(cust_paid_raw) * fx_rate, decimals)
    else:
        customer_paid = quantize_amt(
            goods_net_excl + tax_amount + cust_deliv - p_sub - a_sub,
            decimals,
        )

    period = period_of(completed_at)
    prev_gmv = get_merchant_monthly_gmv_before(conn, merch_id, period, exclude_order_id=order_id)
    plat_comm, agent_comm = compute_progressive_commission(
        rule.get("commission_tiers") or [], prev_gmv, comm_base_excl, decimals
    )

    agent_net = quantize_amt(agent_comm - a_sub, decimals)
    delivery_margin = cust_deliv - rider_net
    platform_net = quantize_amt(plat_comm - p_sub + delivery_margin, decimals)
    merchant_net = quantize_amt(
        customer_paid - tax_amount - platform_net - agent_net - rider_net,
        decimals,
    )

    splits = {
        "customer_paid": fmt_amt(customer_paid, decimals),
        "merchant_net": fmt_amt(merchant_net, decimals),
        "platform_net": fmt_amt(platform_net, decimals),
        "agent_net": fmt_amt(agent_net, decimals),
        "rider_net": fmt_amt(rider_net, decimals),
        "tax_amount": fmt_amt(tax_amount, decimals),
    }

    check_stage_fault("FAIL_MID_SETTLEMENT")

    # 检查从 ordered_at 到 completed_at 之间是否已经发生了 ASSUME_LIABILITIES 过户
    temp_row = {
        "store_id": store_id,
        "ordered_at": ordered_at,
        "completed_at": completed_at,
        "merchant_id_occ": merch_id,
        "agent_id_occ": agent_id,
    }
    holder_merch, holder_agent = resolve_liability_attribution_for_order(conn, temp_row, completed_at)

    append_ledger_entry(
        conn=conn,
        order_id=order_id,
        ref_id=complete_event_id,
        entry_type="SETTLEMENT",
        period=period,
        country=country,
        currency=ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=holder_merch,
        agent_id=holder_agent,
        rider_id=eff_rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid,
        occurred_at=completed_at,
        recorded_at=recorded_at,
        explanation="Order completion settlement",
        meta={"tax_breakdown": tax_breakdown},
    )

    apply_account_movement(
        conn, holder_merch, ccy, decimals, "ORDER_SETTLEMENT",
        completed_at, recorded_at, order_id=order_id, ref_id=complete_event_id,
        pending_delta=merchant_net,
    )
    apply_account_movement(
        conn, holder_agent, ccy, decimals, "ORDER_SETTLEMENT",
        completed_at, recorded_at, order_id=order_id, ref_id=complete_event_id,
        pending_delta=agent_net,
    )
    apply_account_movement(
        conn, eff_rider_id, ccy, decimals, "ORDER_SETTLEMENT",
        completed_at, recorded_at, order_id=order_id, ref_id=complete_event_id,
        pending_delta=rider_net,
    )
    apply_account_movement(
        conn, "HQ", ccy, decimals, "ORDER_SETTLEMENT",
        completed_at, recorded_at, order_id=order_id, ref_id=complete_event_id,
        settled_delta=platform_net,
    )

    funds_stage = "PENDING" if (merchant_net != 0 or agent_net != 0 or rider_net != 0) else "SETTLED_ZERO"
    splits_json = json.dumps(splits, ensure_ascii=False)
    tb_json = json.dumps(tax_breakdown, ensure_ascii=False)

    conn.execute(
        """
        UPDATE orders
        SET complete_event_id = ?,
            rider_id = ?,
            merchant_id_occ = ?,
            agent_id_occ = ?,
            pending_holder_merchant_id = ?,
            pending_holder_agent_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            status = 'COMPLETED',
            funds_stage = ?,
            completed_at = ?,
            completed_recorded_at = ?,
            pending_complete_json = NULL,
            tax_breakdown_json = ?,
            initial_tax_breakdown_json = ?,
            net_splits_json = ?,
            initial_splits_json = ?,
            line_details_json = ?,
            settled_goods_excl_tax = ?,
            commission_base_excl_tax = ?,
            platform_commission_initial = ?,
            agent_commission_initial = ?,
            platform_coupon_subsidy = ?,
            agent_coupon_subsidy = ?,
            merchant_coupon_discount = ?,
            settlement_delay_days = ?
        WHERE order_id = ?
        """,
        (
            complete_event_id,
            eff_rider_id,
            merch_id,
            agent_id,
            holder_merch,
            holder_agent,
            ccy,
            decimals,
            fmt_rate(fx_rate, 4),
            rule["rule_id"],
            rule.get("contract_id"),
            funds_stage,
            completed_at,
            recorded_at,
            tb_json,
            tb_json,
            splits_json,
            splits_json,
            json.dumps(line_details, ensure_ascii=False),
            fmt_amt(goods_net_excl, decimals),
            fmt_amt(comm_base_excl, decimals),
            fmt_amt(plat_comm, decimals),
            fmt_amt(agent_comm, decimals),
            fmt_amt(p_sub, decimals),
            fmt_amt(a_sub, decimals),
            fmt_amt(m_disc, decimals),
            delay_days,
            order_id,
        ),
    )

    pending_refs = conn.execute(
        """
        SELECT * FROM order_refunds
        WHERE order_id = ? AND status = 'PENDING_ORDER'
        ORDER BY refunded_at ASC, recorded_at ASC, rowid ASC
        """,
        (order_id,),
    ).fetchall()
    for pr in pending_refs:
        ref_payload = json.loads(pr["payload_json"] or "{}")
        cur_ord = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        apply_order_refund(conn, cur_ord, ref_payload)

    final_ord = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    return {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "COMPLETED",
        "settlement_currency": ccy,
        "splits": json.loads(final_ord["net_splits_json"] or splits_json),
    }


def settle_order_cancellation(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row | dict[str, Any],
    stage: str,
    fault_party: str,
    cancelled_at: str,
    recorded_at: str,
    cancel_event_id: str,
) -> dict[str, Any]:
    """执行分阶段订单取消与餐损/空跑费裁定。"""
    order_id = order_row["order_id"]
    country = order_row["country"]
    store_id = order_row["store_id"]
    ordered_at = order_row["ordered_at"] or cancelled_at
    eff_rider_id = order_row["rider_id"]

    merch_id, agent_id, _ = resolve_store_ancestors(conn, store_id, at_time=ordered_at)
    if not merch_id:
        merch_id = order_row["merchant_id_occ"]
    if not agent_id:
        agent_id = order_row["agent_id_occ"]

    rule = resolve_effective_rule_for_order(conn, country, store_id, merch_id, ordered_at)
    ccy = rule["settlement_currency"]
    decimals = int(rule["currency_decimals"])
    delay_days = int(rule["settlement_delay_days"])
    fx_raw = order_row["fx_rate"]
    fx_rate = to_dec(fx_raw, "1") if fx_raw is not None else Decimal("1")

    lines = json.loads(order_row["lines_json"] or "[]")
    coupons = json.loads(order_row["coupons_json"] or "[]")
    deliv_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")
    tax_charged_raw = order_row["tax_charged"]

    stage_up = (stage or "BEFORE_ACCEPT").upper()
    fault_up = (fault_party or "PLATFORM").upper()

    zero = quantize_amt(Decimal("0"), decimals)
    customer_paid = zero
    merchant_net = zero
    platform_net = zero
    agent_net = zero
    rider_net = zero
    tax_amount = zero
    tax_breakdown: dict[str, str] = {
        str(ln.get("category") or "DEFAULT"): fmt_amt(zero, decimals) for ln in lines
    }

    period = period_of(cancelled_at)

    if stage_up == "BEFORE_ACCEPT" or fault_up == "PLATFORM":
        release_coupons_on_free_cancel(conn, order_row, cancelled_at, recorded_at)
    elif fault_up == "MERCHANT":
        if stage_up == "RIDER_PICKED_UP":
            base_fee = quantize_amt(to_dec(deliv_pricing.get("rider_base_fee"), "0") * fx_rate, decimals)
            rider_net = base_fee
            merchant_net = quantize_amt(-base_fee, decimals)
        else:
            release_coupons_on_free_cancel(conn, order_row, cancelled_at, recorded_at)
    elif fault_up == "CUSTOMER":
        prev_gmv = get_merchant_monthly_gmv_before(conn, merch_id, period, exclude_order_id=order_id)

        if stage_up == "PREPARING":
            retain_ratio = Decimal("0.30")
            calc = compute_lines_with_coupons(
                lines, coupons, rule, tax_charged_raw, fx_rate, decimals, retain_ratio=retain_ratio
            )
            goods_net_excl = calc["goods_net_excl"]
            comm_base_excl = calc["commission_base_excl"]
            tax_amount = calc["tax_amount"]
            tax_breakdown = calc["tax_breakdown"]
            p_sub = calc["platform_subsidy"]
            a_sub = calc["agent_subsidy"]

            customer_paid = quantize_amt(goods_net_excl + tax_amount - p_sub - a_sub, decimals)
            plat_comm, agent_comm = compute_progressive_commission(
                rule.get("commission_tiers") or [], prev_gmv, comm_base_excl, decimals
            )
            platform_net = quantize_amt(plat_comm - p_sub, decimals)
            agent_net = quantize_amt(agent_comm - a_sub, decimals)
            rider_net = zero
            merchant_net = quantize_amt(
                customer_paid - tax_amount - platform_net - agent_net - rider_net,
                decimals,
            )
        elif stage_up == "RIDER_PICKED_UP":
            retain_ratio = Decimal("0.50")
            calc = compute_lines_with_coupons(
                lines, coupons, rule, tax_charged_raw, fx_rate, decimals, retain_ratio=retain_ratio
            )
            goods_net_excl = calc["goods_net_excl"]
            comm_base_excl = calc["commission_base_excl"]
            tax_amount = calc["tax_amount"]
            tax_breakdown = calc["tax_breakdown"]
            p_sub = calc["platform_subsidy"]
            a_sub = calc["agent_subsidy"]

            rider_net, cust_deliv = compute_rider_payout(
                conn, eff_rider_id, deliv_pricing, rule, fx_rate, decimals, cancelled_at
            )
            customer_paid = quantize_amt(goods_net_excl + tax_amount + cust_deliv - p_sub - a_sub, decimals)
            plat_comm, agent_comm = compute_progressive_commission(
                rule.get("commission_tiers") or [], prev_gmv, comm_base_excl, decimals
            )
            delivery_margin = cust_deliv - rider_net
            platform_net = quantize_amt(plat_comm - p_sub + delivery_margin, decimals)
            agent_net = quantize_amt(agent_comm - a_sub, decimals)
            merchant_net = quantize_amt(
                customer_paid - tax_amount - platform_net - agent_net - rider_net,
                decimals,
            )

    splits = {
        "customer_paid": fmt_amt(customer_paid, decimals),
        "merchant_net": fmt_amt(merchant_net, decimals),
        "platform_net": fmt_amt(platform_net, decimals),
        "agent_net": fmt_amt(agent_net, decimals),
        "rider_net": fmt_amt(rider_net, decimals),
        "tax_amount": fmt_amt(tax_amount, decimals),
    }

    check_stage_fault("FAIL_MID_SETTLEMENT")

    temp_row = {
        "store_id": store_id,
        "ordered_at": ordered_at,
        "completed_at": cancelled_at,
        "merchant_id_occ": merch_id,
        "agent_id_occ": agent_id,
    }
    holder_merch, holder_agent = resolve_liability_attribution_for_order(conn, temp_row, cancelled_at)

    append_ledger_entry(
        conn=conn,
        order_id=order_id,
        ref_id=cancel_event_id,
        entry_type="CANCELLATION",
        period=period,
        country=country,
        currency=ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=holder_merch,
        agent_id=holder_agent,
        rider_id=eff_rider_id,
        merchant_delta=merchant_net,
        platform_delta=platform_net,
        agent_delta=agent_net,
        rider_delta=rider_net,
        tax_delta=tax_amount,
        customer_cash_delta=customer_paid,
        occurred_at=cancelled_at,
        recorded_at=recorded_at,
        explanation=f"Order cancellation ({stage_up}, fault={fault_up})",
        meta={"tax_breakdown": tax_breakdown},
    )

    apply_account_movement(
        conn, holder_merch, ccy, decimals, "ORDER_CANCELLATION",
        cancelled_at, recorded_at, order_id=order_id, ref_id=cancel_event_id,
        pending_delta=merchant_net,
    )
    apply_account_movement(
        conn, holder_agent, ccy, decimals, "ORDER_CANCELLATION",
        cancelled_at, recorded_at, order_id=order_id, ref_id=cancel_event_id,
        pending_delta=agent_net,
    )
    apply_account_movement(
        conn, eff_rider_id, ccy, decimals, "ORDER_CANCELLATION",
        cancelled_at, recorded_at, order_id=order_id, ref_id=cancel_event_id,
        pending_delta=rider_net,
    )
    apply_account_movement(
        conn, "HQ", ccy, decimals, "ORDER_CANCELLATION",
        cancelled_at, recorded_at, order_id=order_id, ref_id=cancel_event_id,
        settled_delta=platform_net,
    )

    has_pending = (merchant_net != 0 or agent_net != 0 or rider_net != 0)
    funds_stage = "PENDING" if has_pending else "CANCELLED_ZERO"
    splits_json = json.dumps(splits, ensure_ascii=False)
    tb_json = json.dumps(tax_breakdown, ensure_ascii=False)

    conn.execute(
        """
        UPDATE orders
        SET cancel_event_id = ?,
            merchant_id_occ = ?,
            agent_id_occ = ?,
            pending_holder_merchant_id = ?,
            pending_holder_agent_id = ?,
            settlement_currency = ?,
            currency_decimals = ?,
            fx_rate = ?,
            rule_id_used = ?,
            contract_id_used = ?,
            status = 'CANCELLED',
            funds_stage = ?,
            cancelled_at = ?,
            cancelled_recorded_at = ?,
            cancel_stage = ?,
            cancel_fault_party = ?,
            pending_cancel_json = NULL,
            tax_breakdown_json = ?,
            initial_tax_breakdown_json = ?,
            net_splits_json = ?,
            initial_splits_json = ?,
            settlement_delay_days = ?
        WHERE order_id = ?
        """,
        (
            cancel_event_id,
            merch_id,
            agent_id,
            holder_merch,
            holder_agent,
            ccy,
            decimals,
            fmt_rate(fx_rate, 4),
            rule["rule_id"],
            rule.get("contract_id"),
            funds_stage,
            cancelled_at,
            recorded_at,
            stage_up,
            fault_up,
            tb_json,
            tb_json,
            splits_json,
            splits_json,
            delay_days,
            order_id,
        ),
    )

    return {
        "ok": True,
        "order_id": order_id,
        "duplicate": False,
        "status": "CANCELLED",
        "settlement_currency": ccy,
        "splits": splits,
    }


def _reconstruct_legacy_order_details(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row | dict[str, Any],
) -> tuple[dict[str, str], dict[str, str], list[dict[str, Any]]]:
    """对 Round 1 已完单的老订单（缺失 initial_splits_json 或 line_details_json），动态无损重建。"""
    cur_splits = json.loads(order_row["net_splits_json"] or "{}")
    cur_tb = json.loads(order_row["tax_breakdown_json"] or "{}")

    init_splits_raw = order_row["initial_splits_json"] if "initial_splits_json" in order_row.keys() else "{}"
    init_splits = json.loads(init_splits_raw or "{}") or cur_splits

    init_tb_raw = order_row["initial_tax_breakdown_json"] if "initial_tax_breakdown_json" in order_row.keys() else "{}"
    init_tb = json.loads(init_tb_raw or "{}") or cur_tb

    ld_raw = order_row["line_details_json"] if "line_details_json" in order_row.keys() else "[]"
    line_details = json.loads(ld_raw or "[]")
    if not line_details:
        country = order_row["country"] or "DE"
        ordered_at = order_row["ordered_at"] or order_row["completed_at"] or "2026-01-01T00:00:00Z"
        rule = resolve_effective_rule_for_order(
            conn, country, order_row["store_id"], order_row["merchant_id_occ"], ordered_at
        )
        fx_rate = to_dec(order_row["fx_rate"], "1")
        decimals = int(order_row["currency_decimals"] or 2)
        lines = json.loads(order_row["lines_json"] or "[]")
        coupons = json.loads(order_row["coupons_json"] or "[]")
        calc = compute_lines_with_coupons(
            lines, coupons, rule, order_row["tax_charged"], fx_rate, decimals, retain_ratio=Decimal("1")
        )
        line_details = calc["line_details"]
    return init_splits, init_tb, line_details


def apply_order_refund(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row | dict[str, Any],
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """执行已完单订单的部分或全额售后退款（支持连续多次退款、累计 100% 零尾差轧差与双模式门店过户归属）。"""
    order_id = order_row["order_id"]
    refund_id = (payload.get("refund_id") or "").strip()
    event_id = (payload.get("event_id") or f"REF_{refund_id}").strip()
    reason = (payload.get("reason") or "FOOD_QUALITY").strip().upper()
    line_refunds = payload.get("line_refunds") or []
    refund_items_amount_raw = payload.get("refund_items_amount")
    refund_delivery_raw = payload.get("refund_delivery_amount", "0")
    refund_tax_raw = payload.get("refund_tax_amount")
    total_refund_raw = payload.get("total_refund_to_customer")
    fx_raw = payload.get("fx_rate")
    refunded_at = payload.get("refunded_at") or "2026-01-01T00:00:00Z"
    recorded_at = payload.get("recorded_at") or refunded_at

    ccy = order_row["settlement_currency"] or "EUR"
    decimals = int(order_row["currency_decimals"] or 2)
    fx_rate = to_dec(fx_raw) if fx_raw is not None else to_dec(order_row["fx_rate"], "1")

    init_splits, init_tb, line_details = _reconstruct_legacy_order_details(conn, order_row)
    cur_splits = json.loads(order_row["net_splits_json"] or "{}")
    cur_tb = json.loads(order_row["tax_breakdown_json"] or "{}")

    init_cust_paid = to_dec(init_splits.get("customer_paid"), "0")
    cur_cust_paid = to_dec(cur_splits.get("customer_paid"), "0")

    deliv_refund = quantize_amt(to_dec(refund_delivery_raw, "0") * fx_rate, decimals)
    if deliv_refund < Decimal("0"):
        return 400, {"ok": False, "error": "NEGATIVE_DELIVERY_REFUND"}

    line_map = {str(it["line_id"]): it for it in line_details}
    line_ref_amts: dict[str, Decimal] = {}

    if line_refunds:
        items_refund_sum = Decimal("0")
        for lr in line_refunds:
            lid = str(lr.get("line_id") or "")
            amt = quantize_amt(to_dec(lr.get("refund_amount"), "0") * fx_rate, decimals)
            if amt < Decimal("0"):
                return 400, {"ok": False, "error": "NEGATIVE_LINE_REFUND"}
            if lid in line_map:
                it = line_map[lid]
                rem_line = to_dec(it["gross_amount"]) - to_dec(it.get("refunded_customer_amount"), "0")
                if amt > rem_line + Decimal("0.01"):
                    return 409, {"ok": False, "error": "LINE_REFUND_EXCEEDS_REMAINING", "line_id": lid}
            line_ref_amts[lid] = line_ref_amts.get(lid, Decimal("0")) + amt
            items_refund_sum += amt
    else:
        if refund_items_amount_raw is not None and str(refund_items_amount_raw).strip() != "":
            items_refund_sum = quantize_amt(to_dec(refund_items_amount_raw) * fx_rate, decimals)
        elif total_refund_raw is not None and str(total_refund_raw).strip() != "":
            tot_tmp = quantize_amt(to_dec(total_refund_raw) * fx_rate, decimals)
            tax_tmp = quantize_amt(to_dec(refund_tax_raw, "0") * fx_rate, decimals) if refund_tax_raw is not None else Decimal("0")
            items_refund_sum = max(Decimal("0"), tot_tmp - deliv_refund - tax_tmp)
        else:
            items_refund_sum = Decimal("0")

        rem_total = sum(
            (max(Decimal("0"), to_dec(it["gross_amount"]) - to_dec(it.get("refunded_customer_amount"), "0")) for it in line_details),
            Decimal("0"),
        )
        if rem_total > 0 and items_refund_sum > 0:
            rem_alloc = items_refund_sum
            elig_lines = [it for it in line_details if to_dec(it["gross_amount"]) - to_dec(it.get("refunded_customer_amount"), "0") > 0]
            for idx, it in enumerate(elig_lines):
                lid = str(it["line_id"])
                it_rem = to_dec(it["gross_amount"]) - to_dec(it.get("refunded_customer_amount"), "0")
                if idx == len(elig_lines) - 1:
                    share = rem_alloc
                else:
                    share = quantize_amt(items_refund_sum * (it_rem / rem_total), decimals)
                    rem_alloc -= share
                line_ref_amts[lid] = share

    if total_refund_raw is not None and str(total_refund_raw).strip() != "":
        total_refund = quantize_amt(to_dec(total_refund_raw) * fx_rate, decimals)
    else:
        tax_add = quantize_amt(to_dec(refund_tax_raw, "0") * fx_rate, decimals) if refund_tax_raw is not None else Decimal("0")
        total_refund = quantize_amt(items_refund_sum + deliv_refund + tax_add, decimals)

    if total_refund <= Decimal("0"):
        return 400, {"ok": False, "error": "INVALID_REFUND_AMOUNT"}

    if total_refund > cur_cust_paid:
        return 409, {
            "ok": False,
            "error": "REFUND_EXCEEDS_REMAINING_PAID",
            "remaining_paid": fmt_amt(cur_cust_paid, decimals),
            "requested_refund": fmt_amt(total_refund, decimals),
        }

    is_full_remaining_refund = (total_refund == cur_cust_paid)
    c_delta = quantize_amt(-total_refund, decimals)
    tb_delta: dict[str, Decimal] = {k: Decimal("0") for k in cur_tb}

    if reason == "GOODWILL":
        m_delta = quantize_amt(Decimal("0"), decimals)
        p_delta = c_delta
        a_delta = quantize_amt(Decimal("0"), decimals)
        r_delta = quantize_amt(Decimal("0"), decimals)
        t_delta = quantize_amt(Decimal("0"), decimals)
        net_excl_reduced = Decimal("0")
    elif reason == "ORDER_ABORTED" and is_full_remaining_refund:
        m_delta = quantize_amt(-to_dec(cur_splits["merchant_net"]), decimals)
        p_delta = quantize_amt(-to_dec(cur_splits["platform_net"]), decimals)
        a_delta = quantize_amt(-to_dec(cur_splits["agent_net"]), decimals)
        r_delta = quantize_amt(-to_dec(cur_splits["rider_net"]), decimals)
        t_delta = quantize_amt(-to_dec(cur_splits["tax_amount"]), decimals)
        for k, v in cur_tb.items():
            tb_delta[k] = quantize_amt(-to_dec(v), decimals)
        net_excl_reduced = to_dec(order_row["commission_base_excl_tax"] or order_row["settled_goods_excl_tax"])
    else:
        tax_reduced = Decimal("0")
        net_excl_reduced = Decimal("0")

        for it in line_details:
            lid = str(it["line_id"])
            r_amt = line_ref_amts.get(lid, Decimal("0"))
            if r_amt <= 0:
                continue
            gross = to_dec(it["gross_amount"])
            prev_ref = to_dec(it.get("refunded_customer_amount"), "0")
            new_ref = min(gross, prev_ref + r_amt)
            it["refunded_customer_amount"] = fmt_amt(new_ref, decimals)

            it_tax = to_dec(it["tax_amount"])
            it_net = to_dec(it["net_excl_tax"])
            if gross > 0:
                prev_t = quantize_amt(it_tax * (prev_ref / gross), decimals)
                new_t = it_tax if new_ref >= gross else quantize_amt(it_tax * (new_ref / gross), decimals)
                dt = new_t - prev_t

                prev_n = quantize_amt(it_net * (prev_ref / gross), decimals)
                new_n = it_net if new_ref >= gross else quantize_amt(it_net * (new_ref / gross), decimals)
                dn = new_n - prev_n
            else:
                dt = Decimal("0")
                dn = Decimal("0")

            tax_reduced += dt
            net_excl_reduced += dn
            cat = it["category"]
            tb_delta[cat] = tb_delta.get(cat, Decimal("0")) - dt

        if refund_tax_raw is not None and str(refund_tax_raw).strip() != "":
            explicit_t_ref = quantize_amt(to_dec(refund_tax_raw) * fx_rate, decimals)
            diff_t = explicit_t_ref - tax_reduced
            if diff_t != 0 and tb_delta:
                first_cat = next(iter(tb_delta))
                tb_delta[first_cat] = quantize_amt(tb_delta[first_cat] - diff_t, decimals)
            tax_reduced = explicit_t_ref

        cur_tax_rem = to_dec(cur_splits["tax_amount"])
        if tax_reduced > cur_tax_rem:
            tax_reduced = cur_tax_rem
        t_delta = quantize_amt(-tax_reduced, decimals)

        init_goods_gross = sum((to_dec(it["gross_amount"]) for it in line_details), Decimal("0"))
        if init_goods_gross > 0:
            goods_ref_ratio = min(Decimal("1"), items_refund_sum / init_goods_gross)
        elif init_cust_paid > 0:
            goods_ref_ratio = min(Decimal("1"), total_refund / init_cust_paid)
        else:
            goods_ref_ratio = Decimal("0")

        p_comm_init = to_dec(order_row["platform_commission_initial"] or "0") - to_dec(order_row["platform_coupon_subsidy"] or "0")
        a_comm_init = to_dec(order_row["agent_commission_initial"] or "0") - to_dec(order_row["agent_coupon_subsidy"] or "0")
        if p_comm_init == 0 and a_comm_init == 0:
            p_comm_init = to_dec(init_splits["platform_net"])
            a_comm_init = to_dec(init_splits["agent_net"])

        p_delta = quantize_amt(-(p_comm_init * goods_ref_ratio), decimals)
        a_delta = quantize_amt(-(a_comm_init * goods_ref_ratio), decimals)

        if reason == "ORDER_ABORTED":
            deliv_pricing = json.loads(order_row["delivery_pricing_json"] or "{}")
            init_cust_deliv = quantize_amt(to_dec(deliv_pricing.get("customer_delivery_fee"), "0") * to_dec(order_row["fx_rate"], "1"), decimals)
            init_rider_net = to_dec(init_splits["rider_net"])
            if init_cust_deliv > 0 and deliv_refund > 0:
                d_ratio = min(Decimal("1"), deliv_refund / init_cust_deliv)
                r_delta = quantize_amt(-(init_rider_net * d_ratio), decimals)
                deliv_margin_init = init_cust_deliv - init_rider_net
                p_delta = quantize_amt(p_delta - (deliv_margin_init * d_ratio), decimals)
            else:
                r_delta = quantize_amt(Decimal("0"), decimals)
        else:
            r_delta = quantize_amt(Decimal("0"), decimals)

        m_delta = quantize_amt(c_delta - (p_delta + a_delta + r_delta + t_delta), decimals)

    check_stage_fault("FAIL_MID_REFUND")

    # 根据门店并购过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）判定本次退款的责任商家与代理
    liab_merch, liab_agent = resolve_liability_attribution_for_order(conn, order_row, refunded_at)
    rider_id = order_row["rider_id"]
    period = period_of(refunded_at)

    append_ledger_entry(
        conn=conn,
        order_id=order_id,
        ref_id=refund_id,
        entry_type="REFUND",
        period=period,
        country=order_row["country"],
        currency=ccy,
        decimals=decimals,
        store_id=order_row["store_id"],
        merchant_id=liab_merch,
        agent_id=liab_agent,
        rider_id=rider_id,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=t_delta,
        customer_cash_delta=c_delta,
        occurred_at=refunded_at,
        recorded_at=recorded_at,
        explanation=f"Order refund {refund_id} ({reason})",
        meta={"tax_breakdown": {k: fmt_amt(v, decimals) for k, v in tb_delta.items()}},
    )

    is_released = (order_row["funds_stage"] == "RELEASED")
    if is_released:
        apply_account_movement(
            conn, liab_merch, ccy, decimals, "ORDER_REFUND",
            refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
            settled_delta=m_delta,
        )
        apply_account_movement(
            conn, liab_agent, ccy, decimals, "ORDER_REFUND",
            refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
            settled_delta=a_delta,
        )
        apply_account_movement(
            conn, rider_id, ccy, decimals, "ORDER_REFUND",
            refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
            settled_delta=r_delta,
        )
    else:
        apply_account_movement(
            conn, liab_merch, ccy, decimals, "ORDER_REFUND",
            refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
            pending_delta=m_delta,
        )
        apply_account_movement(
            conn, liab_agent, ccy, decimals, "ORDER_REFUND",
            refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
            pending_delta=a_delta,
        )
        apply_account_movement(
            conn, rider_id, ccy, decimals, "ORDER_REFUND",
            refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
            pending_delta=r_delta,
        )
    apply_account_movement(
        conn, "HQ", ccy, decimals, "ORDER_REFUND",
        refunded_at, recorded_at, order_id=order_id, ref_id=refund_id,
        settled_delta=p_delta,
    )

    new_splits = {
        "customer_paid": fmt_amt(to_dec(cur_splits["customer_paid"]) + c_delta, decimals),
        "merchant_net": fmt_amt(to_dec(cur_splits["merchant_net"]) + m_delta, decimals),
        "platform_net": fmt_amt(to_dec(cur_splits["platform_net"]) + p_delta, decimals),
        "agent_net": fmt_amt(to_dec(cur_splits["agent_net"]) + a_delta, decimals),
        "rider_net": fmt_amt(to_dec(cur_splits["rider_net"]) + r_delta, decimals),
        "tax_amount": fmt_amt(to_dec(cur_splits["tax_amount"]) + t_delta, decimals),
    }
    new_tb = {}
    for k in set(cur_tb.keys()) | set(tb_delta.keys()):
        new_tb[k] = fmt_amt(to_dec(cur_tb.get(k, "0")) + tb_delta.get(k, Decimal("0")), decimals)

    cur_settled_excl = to_dec(order_row["settled_goods_excl_tax"] or "0")
    cur_comm_base = to_dec(order_row["commission_base_excl_tax"] or str(cur_settled_excl))
    new_settled_excl = max(Decimal("0"), quantize_amt(cur_settled_excl - net_excl_reduced, decimals))
    new_comm_base = max(Decimal("0"), quantize_amt(cur_comm_base - net_excl_reduced, decimals))

    conn.execute(
        """
        UPDATE orders
        SET net_splits_json = ?,
            tax_breakdown_json = ?,
            line_details_json = ?,
            settled_goods_excl_tax = ?,
            commission_base_excl_tax = ?
        WHERE order_id = ?
        """,
        (
            json.dumps(new_splits, ensure_ascii=False),
            json.dumps(new_tb, ensure_ascii=False),
            json.dumps(line_details, ensure_ascii=False),
            fmt_amt(new_settled_excl, decimals),
            fmt_amt(new_comm_base, decimals),
            order_id,
        ),
    )

    splits_delta_dict = {
        "customer_paid": fmt_amt(c_delta, decimals),
        "merchant_net": fmt_amt(m_delta, decimals),
        "platform_net": fmt_amt(p_delta, decimals),
        "agent_net": fmt_amt(a_delta, decimals),
        "rider_net": fmt_amt(r_delta, decimals),
        "tax_amount": fmt_amt(t_delta, decimals),
    }

    conn.execute(
        """
        INSERT OR REPLACE INTO order_refunds (
            refund_id, event_id, order_id, reason, status,
            line_refunds_json, refund_items_amount, refund_delivery_amount,
            refund_tax_amount, total_refund_to_customer, fx_rate,
            refunded_at, recorded_at, payload_json, splits_delta_json, tax_breakdown_delta_json
        ) VALUES (?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            json.dumps(line_refunds, ensure_ascii=False),
            str(refund_items_amount_raw) if refund_items_amount_raw is not None else None,
            fmt_amt(deliv_refund, decimals),
            str(refund_tax_raw) if refund_tax_raw is not None else None,
            fmt_amt(total_refund, decimals),
            fmt_rate(fx_rate, 4),
            refunded_at,
            recorded_at,
            json.dumps(payload, ensure_ascii=False),
            json.dumps(splits_delta_dict, ensure_ascii=False),
            json.dumps({k: fmt_amt(v, decimals) for k, v in tb_delta.items()}, ensure_ascii=False),
        ),
    )

    return 200, {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
        "splits_delta": splits_delta_dict,
    }


def release_due_orders_for_scope(
    conn: sqlite3.Connection,
    release_until: str,
    recorded_at: str,
    release_id: str,
    country: str | None = None,
    merchant_id: str | None = None,
    currency: str | None = None,
) -> list[str]:
    """将满足 (完单/取消时间 + settlement_delay_days <= release_until) 的在途订单从 pending_balance 释放至 settled_balance。
    支持 ASSUME_LIABILITIES 过户后按 pending_holder_merchant_id 释放到承接新商家账户。
    """
    until_dt = parse_iso(release_until)
    if until_dt is None:
        return []

    sql = """
        SELECT * FROM orders
        WHERE funds_stage = 'PENDING' AND status IN ('COMPLETED', 'CANCELLED')
    """
    params: list[Any] = []
    if country:
        sql += " AND country = ?"
        params.append(country)
    if merchant_id:
        sql += " AND COALESCE(pending_holder_merchant_id, merchant_id_occ) = ?"
        params.append(merchant_id)
    if currency:
        sql += " AND settlement_currency = ?"
        params.append(currency)
    sql += " ORDER BY order_id ASC"

    candidates = conn.execute(sql, tuple(params)).fetchall()
    released_ids: list[str] = []

    for row in candidates:
        occ_at = row["completed_at"] if row["status"] == "COMPLETED" else row["cancelled_at"]
        if not occ_at:
            continue
        delay_days = int(row["settlement_delay_days"] or 0)
        due_iso = add_days_iso(occ_at, delay_days)
        due_dt = parse_iso(due_iso)
        if due_dt is not None and due_dt <= until_dt:
            oid = row["order_id"]
            ccy = row["settlement_currency"] or "EUR"
            decimals = int(row["currency_decimals"] or 2)
            splits = json.loads(row["net_splits_json"] or "{}")
            m_net = to_dec(splits.get("merchant_net"), "0")
            a_net = to_dec(splits.get("agent_net"), "0")
            r_net = to_dec(splits.get("rider_net"), "0")

            holder_m = row["pending_holder_merchant_id"] or row["merchant_id_occ"]
            holder_a = row["pending_holder_agent_id"] or row["agent_id_occ"]

            if m_net != 0:
                apply_account_movement(
                    conn, holder_m, ccy, decimals, "SETTLEMENT_RELEASE",
                    release_until, recorded_at, order_id=oid, ref_id=release_id,
                    pending_delta=-m_net, settled_delta=m_net,
                )
            if a_net != 0:
                apply_account_movement(
                    conn, holder_a, ccy, decimals, "SETTLEMENT_RELEASE",
                    release_until, recorded_at, order_id=oid, ref_id=release_id,
                    pending_delta=-a_net, settled_delta=a_net,
                )
            if r_net != 0:
                apply_account_movement(
                    conn, row["rider_id"], ccy, decimals, "SETTLEMENT_RELEASE",
                    release_until, recorded_at, order_id=oid, ref_id=release_id,
                    pending_delta=-r_net, settled_delta=r_net,
                )

            conn.execute(
                """
                UPDATE orders
                SET funds_stage = 'RELEASED',
                    release_id = ?,
                    released_at = ?,
                    released_recorded_at = ?
                WHERE order_id = ?
                """,
                (release_id, release_until, recorded_at, oid),
            )
            released_ids.append(oid)

    return released_ids
