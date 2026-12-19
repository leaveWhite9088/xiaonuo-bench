# -*- coding: utf-8 -*-
"""投诉争议冻结与仲裁、增值服务费扣收、穿仓欠款主动追偿冲抵、月度超额累进阶梯清算回补及三类审计对账报表。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from accounts import (
    apply_account_movement,
    apply_settled_delta_with_debt,
    ensure_account,
    get_account_balance,
    infer_currency_decimals,
    record_ledger_entry,
)
from db import check_stage_fault
from orders import release_order_pending_funds
from orgs import (
    check_actor_can_view_entity,
    get_ancestors,
    get_org_snapshot,
    get_rider_at,
)
from rules import compute_progressive_commission, resolve_effective_rule
from treasury import resolve_order_liability_holder
from utils import AppError, fmt_dec, now_iso, parse_iso, period_of, quantize_dec, to_dec, to_iso


VALID_DISPUTE_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


# -------------------- #20–#22 投诉争议冻结与仲裁闭环 --------------------

def open_dispute(conn: sqlite3.Connection, payload: dict) -> dict:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    freeze_amt = to_dec(payload.get("freeze_amount"), field="freeze_amount")
    currency = str(payload.get("currency") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    opened_at = to_iso(payload.get("opened_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or opened_at

    if not dispute_id or not merchant_id or not currency or freeze_amt is None or freeze_amt < Decimal("0"):
        raise AppError(400, "INVALID_DISPUTE", "Missing or invalid dispute parameters")

    # 若关联了具体订单且该门店已发生承债并购过户（ASSUME_LIABILITIES），自动对齐实际承责商家
    if order_id:
        ord_r = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_r:
            liab_m, _ = resolve_order_liability_holder(conn, ord_r, opened_at)
            merchant_id = liab_m

    existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "dispute_id": dispute_id,
            "status": existing["status"],
            "frozen_amount": existing["frozen_amount"],
        }

    decimals = infer_currency_decimals(conn, currency)
    fz_q = quantize_dec(freeze_amt, decimals)
    fz_str = fmt_dec(fz_q, decimals)
    zero_str = fmt_dec(Decimal("0"), decimals)

    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, currency, currency_decimals,
            initial_freeze_amount, frozen_amount, status, penalty_total,
            reason, opened_at, opened_recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, ?)
        """,
        (
            dispute_id, order_id, merchant_id, currency, decimals,
            fz_str, fz_str, zero_str, reason, opened_at, recorded_at,
        ),
    )

    if fz_q > Decimal("0"):
        apply_account_movement(
            conn,
            entity_id=merchant_id,
            currency=currency,
            decimals=decimals,
            frozen_delta=fz_q,
            ref_type="DISPUTE_OPEN",
            ref_id=dispute_id,
            order_id=order_id or None,
            occurred_at=opened_at,
            recorded_at=recorded_at,
        )

    return {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fz_str,
    }


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict) -> dict:
    event_id = str(payload.get("event_id") or "").strip() or None
    verdict = str(payload.get("verdict") or "").strip().upper()
    penalty_raw = to_dec(payload.get("penalty_total", "0"), field="penalty_total") or Decimal("0")
    m_ratio_raw = payload.get("merchant_penalty_ratio")
    m_ratio = to_dec(m_ratio_raw, field="merchant_penalty_ratio") if m_ratio_raw is not None else Decimal("1.00")
    occurred_at = to_iso(payload.get("occurred_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or occurred_at

    if verdict not in VALID_DISPUTE_VERDICTS:
        raise AppError(400, "INVALID_VERDICT", f"Invalid verdict: {verdict}")
    if penalty_raw < Decimal("0"):
        raise AppError(400, "INVALID_PENALTY", "penalty_total must be >= 0")
    if m_ratio is None or m_ratio < Decimal("0") or m_ratio > Decimal("1"):
        raise AppError(400, "INVALID_PENALTY_RATIO", "merchant_penalty_ratio must be in [0, 1]")

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if not disp:
        raise AppError(404, "DISPUTE_NOT_FOUND", f"Dispute not found: {dispute_id}")

    if disp["status"] == "RESOLVED":
        if event_id and disp["resolve_event_id"] == event_id:
            return {
                "ok": True,
                "dispute_id": dispute_id,
                "status": "RESOLVED",
                "verdict": disp["verdict"],
            }
        return {
            "ok": True,
            "dispute_id": dispute_id,
            "status": "RESOLVED",
            "verdict": disp["verdict"],
        }

    frozen_merchant_id = disp["merchant_id"]
    merchant_id = frozen_merchant_id
    order_id = disp["order_id"] or None
    ccy = disp["currency"]
    decimals = int(disp["currency_decimals"])
    cur_frozen = Decimal(disp["frozen_amount"])
    penalty_q = quantize_dec(penalty_raw, decimals)

    # 定位责任商家与关联区域代理（若在立案后、仲裁结案前门店发生了 ASSUME_LIABILITIES 承债过户，则由新承债商家及其代理承担！）
    agent_id = ""
    country = ""
    store_id = None
    if order_id:
        ord_r = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_r:
            liab_m, liab_a = resolve_order_liability_holder(conn, ord_r, occurred_at)
            merchant_id = liab_m
            agent_id = liab_a
            country = ord_r["country"] or ""
            store_id = ord_r["store_id"]
    if not agent_id:
        nodes = get_org_snapshot(conn, at=occurred_at)
        m_node = nodes.get(merchant_id) or get_org_snapshot(conn).get(merchant_id)
        if m_node:
            agent_id = m_node.get("parent_id") or ""
            country = country or m_node.get("country") or ""

    # 1. 先解除原冻结商家名下的全部冻结额度
    if cur_frozen > Decimal("0"):
        apply_account_movement(
            conn,
            entity_id=frozen_merchant_id,
            currency=ccy,
            decimals=decimals,
            frozen_delta=-cur_frozen,
            ref_type="DISPUTE_UNFREEZE",
            ref_id=dispute_id,
            order_id=order_id,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )

    check_stage_fault("FAIL_MID_DISPUTE_RESOLVE")

    # 2. 按裁决类型计算罚没并写入总账（必须全部进总账闭环！）
    m_delta = Decimal("0")
    a_delta = Decimal("0")
    p_delta = Decimal("0")

    if verdict == "DISMISS":
        penalty_q = Decimal("0")
    elif verdict == "MERCHANT_PENALTY":
        m_delta = -penalty_q
        p_delta = penalty_q
    elif verdict == "SPLIT_LIABILITY":
        m_pen = quantize_dec(penalty_q * m_ratio, decimals)
        a_pen = penalty_q - m_pen
        m_delta = -m_pen
        a_delta = -a_pen
        p_delta = penalty_q

    record_ledger_entry(
        conn,
        order_id=order_id,
        ref_id=dispute_id,
        entry_type="DISPUTE_PENALTY" if verdict != "DISMISS" else "DISPUTE_DISMISS",
        country=country,
        currency=ccy,
        decimals=decimals,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id or None,
        rider_id=None,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=Decimal("0"),
        tax_delta=Decimal("0"),
        customer_cash_delta=Decimal("0"),
        funds_pool="SETTLED",
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Dispute {dispute_id} resolved with verdict={verdict}",
    )

    for ent_id, delta in (
        (merchant_id, m_delta),
        (agent_id, a_delta),
        ("HQ", p_delta),
    ):
        if ent_id and delta != Decimal("0"):
            apply_settled_delta_with_debt(
                conn,
                entity_id=ent_id,
                currency=ccy,
                decimals=decimals,
                delta=delta,
                ref_type="DISPUTE_RESOLVE",
                ref_id=dispute_id,
                order_id=order_id,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )

    zero_str = fmt_dec(Decimal("0"), decimals)
    conn.execute(
        """
        UPDATE disputes SET
            frozen_amount = ?,
            status = 'RESOLVED',
            verdict = ?,
            penalty_total = ?,
            merchant_penalty_ratio = ?,
            resolved_at = ?,
            resolved_recorded_at = ?,
            resolve_event_id = ?
        WHERE dispute_id = ?
        """,
        (
            zero_str,
            verdict,
            fmt_dec(penalty_q, decimals),
            str(m_ratio),
            occurred_at,
            recorded_at,
            event_id,
            dispute_id,
        ),
    )

    return {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "RESOLVED",
        "verdict": verdict,
    }


def get_dispute(conn: sqlite3.Connection, actor_id: str, dispute_id: str, query: dict[str, str]) -> dict:
    as_of = query.get("as_of")
    as_of_dt = parse_iso(as_of) if as_of else None

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if not disp:
        raise AppError(404, "DISPUTE_NOT_FOUND", f"Dispute not found: {dispute_id}")

    if as_of_dt is not None:
        op_rec = parse_iso(disp["opened_recorded_at"])
        if op_rec and op_rec > as_of_dt:
            raise AppError(404, "DISPUTE_NOT_FOUND_AS_OF", f"Dispute not yet recorded at {as_of}")

    check_actor_can_view_entity(conn, actor_id, disp["merchant_id"], as_of=as_of)
    decimals = int(disp["currency_decimals"])

    status = disp["status"]
    verdict = disp["verdict"]
    frozen_amt = disp["frozen_amount"]
    penalty_tot = disp["penalty_total"]

    if as_of_dt is not None and disp["resolved_recorded_at"]:
        res_rec = parse_iso(disp["resolved_recorded_at"])
        if res_rec and res_rec > as_of_dt:
            status = "OPEN"
            verdict = None
            frozen_amt = disp["initial_freeze_amount"]
            penalty_tot = fmt_dec(Decimal("0"), decimals)

    return {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": disp["order_id"],
        "merchant_id": disp["merchant_id"],
        "currency": disp["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": frozen_amt,
        "penalty_total": penalty_tot,
    }


# -------------------- #23 扣收商家增值服务费 --------------------

def charge_value_added(conn: sqlite3.Connection, payload: dict) -> dict:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    service_type = str(payload.get("service_type") or "VAS").strip()
    amt_ex_tax = to_dec(payload.get("amount_ex_tax"), field="amount_ex_tax")
    tax_rate = to_dec(payload.get("tax_rate", "0"), field="tax_rate") or Decimal("0")
    occurred_at = to_iso(payload.get("occurred_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or occurred_at

    if not charge_id or not merchant_id or not currency or amt_ex_tax is None or amt_ex_tax <= Decimal("0") or tax_rate < Decimal("0"):
        raise AppError(400, "INVALID_VAS_CHARGE", "Invalid value-added charge parameters")

    existing = conn.execute("SELECT * FROM vas_charges WHERE charge_id = ?", (charge_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": existing["total_charged"],
            "debt_incurred": existing["debt_incurred"],
        }

    decimals = infer_currency_decimals(conn, currency)
    ex_q = quantize_dec(amt_ex_tax, decimals)
    tax_q = quantize_dec(ex_q * tax_rate, decimals)
    tot_q = ex_q + tax_q

    nodes = get_org_snapshot(conn, at=occurred_at)
    m_node = nodes.get(merchant_id) or get_org_snapshot(conn).get(merchant_id)
    agent_id = (m_node.get("parent_id") or None) if m_node else None
    if not country and m_node:
        country = m_node.get("country") or ""

    # 商家记 -(不含税费 + 税额)，平台记 +不含税费，税款记 +税额（五方总和严格等于 0！）
    record_ledger_entry(
        conn,
        order_id=None,
        ref_id=charge_id,
        entry_type="VALUE_ADDED_FEE",
        country=country,
        currency=currency,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=agent_id,
        merchant_delta=-tot_q,
        platform_delta=ex_q,
        agent_delta=Decimal("0"),
        rider_delta=Decimal("0"),
        tax_delta=tax_q,
        customer_cash_delta=Decimal("0"),
        funds_pool="SETTLED",
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added service charge ({service_type})",
    )

    debt_inc = apply_settled_delta_with_debt(
        conn,
        entity_id=merchant_id,
        currency=currency,
        decimals=decimals,
        delta=-tot_q,
        ref_type="VAS_CHARGE",
        ref_id=charge_id,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
    )
    apply_settled_delta_with_debt(
        conn,
        entity_id="HQ",
        currency=currency,
        decimals=decimals,
        delta=ex_q,
        ref_type="VAS_REVENUE",
        ref_id=charge_id,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
    )

    tot_s = fmt_dec(tot_q, decimals)
    debt_s = fmt_dec(debt_inc, decimals)
    conn.execute(
        """
        INSERT INTO vas_charges (
            charge_id, merchant_id, country, currency, currency_decimals,
            service_type, amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
            period, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id, merchant_id, country, currency, decimals,
            service_type, fmt_dec(ex_q, decimals), str(tax_rate), fmt_dec(tax_q, decimals),
            tot_s, debt_s, period_of(occurred_at), occurred_at, recorded_at,
        ),
    )

    return {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": tot_s,
        "debt_incurred": debt_s,
    }


# -------------------- #24 穿仓欠款主动追偿冲抵 --------------------

def clawback_debt(conn: sqlite3.Connection, payload: dict) -> dict:
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    recorded_at = to_iso(payload.get("recorded_at")) or now_iso()

    if not clawback_id or not merchant_id or not currency:
        raise AppError(400, "INVALID_CLAWBACK", "clawback_id, merchant_id, currency required")

    existing = conn.execute("SELECT * FROM debt_clawbacks WHERE clawback_id = ?", (clawback_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": existing["merchant_id"],
            "recovered_amount": existing["recovered_amount"],
            "remaining_debt": existing["remaining_debt"],
        }

    decimals = infer_currency_decimals(conn, currency)
    acc_before = ensure_account(conn, merchant_id, currency, decimals)
    debt_before = Decimal(acc_before["debt_balance"])

    rec_dt = parse_iso(recorded_at)
    # 1. 将该商家名下已满担保期（release_due_at <= recorded_at）的 PENDING 订单提前释放结转（释放过程会自动冲抵 debt_balance）
    matured_orders = conn.execute(
        """
        SELECT * FROM orders
        WHERE merchant_id_at_occurrence = ? AND settlement_currency = ?
          AND funds_stage = 'PENDING' AND release_due_at IS NOT NULL
        ORDER BY settled_at ASC, order_id ASC
        """,
        (merchant_id, currency),
    ).fetchall()

    for ord_row in matured_orders:
        due_dt = parse_iso(ord_row["release_due_at"])
        if rec_dt and due_dt and due_dt <= rec_dt:
            release_order_pending_funds(conn, ord_row, clawback_id, recorded_at, recorded_at)

    # 2. 检查账上是否仍有自由可用 settled_balance 可进一步冲抵剩余 debt_balance
    acc_mid = ensure_account(conn, merchant_id, currency, decimals)
    cur_debt = Decimal(acc_mid["debt_balance"])
    cur_settled = Decimal(acc_mid["settled_balance"])
    cur_frozen = Decimal(acc_mid["frozen_balance"])
    cur_pw = Decimal(acc_mid["pending_withdrawal"])
    cur_withdrawn = Decimal(acc_mid["withdrawn_total"])

    free_settled = max(Decimal("0"), cur_settled - cur_withdrawn - cur_frozen - cur_pw)
    if cur_debt > Decimal("0") and free_settled > Decimal("0"):
        offset = min(cur_debt, free_settled)
        apply_account_movement(
            conn,
            entity_id=merchant_id,
            currency=currency,
            decimals=decimals,
            settled_delta=-offset,
            debt_delta=-offset,
            ref_type="DEBT_CLAWBACK_OFFSET",
            ref_id=clawback_id,
            occurred_at=recorded_at,
            recorded_at=recorded_at,
        )

    acc_after = ensure_account(conn, merchant_id, currency, decimals)
    debt_after = Decimal(acc_after["debt_balance"])
    recovered = max(Decimal("0"), debt_before - debt_after)

    rec_s = fmt_dec(recovered, decimals)
    rem_s = fmt_dec(debt_after, decimals)

    conn.execute(
        """
        INSERT INTO debt_clawbacks (clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (clawback_id, merchant_id, currency, rec_s, rem_s, recorded_at),
    )

    return {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": rec_s,
        "remaining_debt": rem_s,
    }


# -------------------- #25 月度超额累进阶梯清算回补 --------------------

def settle_period_brackets(conn: sqlite3.Connection, payload: dict) -> dict:
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    settled_at = to_iso(payload.get("settled_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or settled_at

    if not settlement_id or not country or not period:
        raise AppError(400, "INVALID_BRACKET_SETTLEMENT", "settlement_id, country, period required")

    existing = conn.execute(
        "SELECT response_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if existing:
        return json.loads(existing["response_json"])

    # 查找该国在该月有已完单订单的所有商家
    ord_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND status = 'COMPLETED'
        ORDER BY settled_at ASC, order_id ASC
        """,
        (country,),
    ).fetchall()

    orders_by_merch: dict[str, list[sqlite3.Row]] = {}
    for r in ord_rows:
        if r["settled_at"] and period_of(r["settled_at"]) == period:
            orders_by_merch.setdefault(r["merchant_id_at_occurrence"], []).append(r)

    adjustments: list[dict] = []

    for merch_id in sorted(orders_by_merch.keys()):
        m_orders = orders_by_merch[merch_id]
        if not m_orders:
            continue

        sample_ord = m_orders[-1]
        ccy = sample_ord["settlement_currency"]
        decimals = int(sample_ord["currency_decimals"])
        agent_id = sample_ord["agent_id_at_occurrence"]

        # 1. 计算该月最终真实有效净抽成基数（各已完成订单的初始 comm_base 减去非 GOODWILL 退款冲回的 gmv）
        # 同时统计该月各单实时结算 + 退款已实际记账的净平台佣金与净代理佣金
        true_month_comm_base = Decimal("0")
        booked_plat_comm = Decimal("0")
        booked_agent_comm = Decimal("0")

        for ord_r in m_orders:
            oid = ord_r["order_id"]
            extra = json.loads(ord_r["extra_json"] or "{}")
            init_net_gmv = Decimal(ord_r["net_goods_gmv"] or "0")
            init_comm_base = Decimal(extra.get("comm_base") or ord_r["net_goods_gmv"] or "0")
            splits = json.loads(ord_r["splits_json"] or "{}")

            if extra.get("platform_comm") is not None:
                init_p_comm = Decimal(extra["platform_comm"])
                init_a_comm = Decimal(extra["agent_comm"])
            else:
                # 兼容 R1 老单快照
                m_net_0 = Decimal(splits.get("merchant_net", "0"))
                a_net_0 = Decimal(splits.get("agent_net", "0"))
                init_a_comm = a_net_0
                init_p_comm = max(Decimal("0"), init_net_gmv - m_net_0 - a_net_0)

            # 查询该单全部已生效退款
            rfs = conn.execute(
                "SELECT * FROM order_refunds WHERE order_id = ? AND status = 'APPLIED' ORDER BY seq ASC",
                (oid,),
            ).fetchall()
            ord_ref_gmv_delta = sum((Decimal(rf["gmv_delta"] or "0") for rf in rfs), Decimal("0"))
            ord_rem_gmv = max(Decimal("0"), init_net_gmv + ord_ref_gmv_delta)

            if init_net_gmv > Decimal("0"):
                rem_ratio = ord_rem_gmv / init_net_gmv
            else:
                rem_ratio = Decimal("0")

            ord_rem_comm_base = init_comm_base if rem_ratio == Decimal("1") else quantize_dec(init_comm_base * rem_ratio, decimals)
            true_month_comm_base += ord_rem_comm_base

            # 该单已记账净佣金 = 初始佣金 * rem_ratio（精确对齐累计退款轧差后的剩余已收佣金）
            ord_booked_p = init_p_comm if rem_ratio == Decimal("1") else (init_p_comm - quantize_dec(init_p_comm * (Decimal("1") - rem_ratio), decimals))
            ord_booked_a = init_a_comm if rem_ratio == Decimal("1") else (init_a_comm - quantize_dec(init_a_comm * (Decimal("1") - rem_ratio), decimals))
            booked_plat_comm += ord_booked_p
            booked_agent_comm += ord_booked_a

        # 加上该月此前已执行过的阶梯清算 ADJUSTMENT 分录（不管当时因封账顺延落到了哪个月，通过 meta_json.bracket_period 或同月 period 识别，保证严格幂等！）
        prev_adjs = conn.execute(
            """
            SELECT * FROM ledger_entries
            WHERE merchant_id = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
            """,
            (merch_id, ccy),
        ).fetchall()
        for pa in prev_adjs:
            meta = json.loads(pa["meta_json"] or "{}") if "meta_json" in pa.keys() and pa["meta_json"] else {}
            if meta.get("rebate_year"):
                continue
            b_per = meta.get("bracket_period") or pa["period"]
            if b_per == period:
                booked_plat_comm += Decimal(pa["platform_delta"])
                booked_agent_comm += Decimal(pa["agent_delta"])

        # 2. 按商家协议/国家规则重算全月真实有效总额应缴的超额累进佣金
        eff_rule = resolve_effective_rule(conn, country, None, merch_id, settled_at)
        # 若门店级有单独协议但商家级无，也检查样本门店协议
        if not eff_rule.get("contract_id") and len({r["store_id"] for r in m_orders}) == 1:
            eff_rule = resolve_effective_rule(conn, country, sample_ord["store_id"], merch_id, settled_at)

        target_plat_comm, target_agent_comm = compute_progressive_commission(
            eff_rule.get("commission_tiers") or [],
            Decimal("0"),
            true_month_comm_base,
            decimals,
        )

        delta_plat = target_plat_comm - booked_plat_comm
        delta_agent = target_agent_comm - booked_agent_comm
        delta_merch = -(delta_plat + delta_agent)

        if delta_plat == Decimal("0") and delta_agent == Decimal("0") and delta_merch == Decimal("0"):
            continue

        record_ledger_entry(
            conn,
            order_id=None,
            ref_id=settlement_id,
            entry_type="ADJUSTMENT",
            period=period,
            country=country,
            currency=ccy,
            decimals=decimals,
            merchant_id=merch_id,
            agent_id=agent_id,
            merchant_delta=delta_merch,
            platform_delta=delta_plat,
            agent_delta=delta_agent,
            rider_delta=Decimal("0"),
            tax_delta=Decimal("0"),
            customer_cash_delta=Decimal("0"),
            funds_pool="SETTLED",
            occurred_at=settled_at,
            recorded_at=recorded_at,
            explanation=f"Monthly progressive bracket true-up for {period}",
            meta={"bracket_period": period, "settlement_id": settlement_id},
        )

        for ent_id, d_amt in (
            (merch_id, delta_merch),
            (agent_id, delta_agent),
            ("HQ", delta_plat),
        ):
            if ent_id and d_amt != Decimal("0"):
                apply_settled_delta_with_debt(
                    conn,
                    entity_id=ent_id,
                    currency=ccy,
                    decimals=decimals,
                    delta=d_amt,
                    ref_type="BRACKET_ADJUSTMENT",
                    ref_id=settlement_id,
                    occurred_at=settled_at,
                    recorded_at=recorded_at,
                )

        adjustments.append({
            "merchant_id": merch_id,
            "currency": ccy,
            "delta_merchant_net": fmt_dec(delta_merch, decimals),
            "delta_platform_net": fmt_dec(delta_plat, decimals),
            "delta_agent_net": fmt_dec(delta_agent, decimals),
        })

    resp = {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }
    conn.execute(
        """
        INSERT INTO bracket_settlements (settlement_id, country, period, response_json, settled_at, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (settlement_id, country, period, json.dumps(resp, ensure_ascii=False), settled_at, recorded_at),
    )
    return resp


# -------------------- #26–#28 多视角审计对账报表 --------------------

def get_org_ledger_report(conn: sqlite3.Connection, actor_id: str, org_id: str, query: dict[str, str]) -> dict:
    period = query.get("period")
    as_of = query.get("as_of")
    attr_mode = (query.get("attribution_mode") or "OCCURRENCE").strip().upper()
    if attr_mode not in ("OCCURRENCE", "CURRENT"):
        raise AppError(400, "INVALID_ATTRIBUTION_MODE", f"Invalid attribution_mode: {attr_mode}")

    nodes = get_org_snapshot(conn, as_of=as_of)
    if org_id not in nodes:
        raise AppError(404, "ORG_NOT_FOUND", f"Org not found: {org_id}")

    check_actor_can_view_entity(conn, actor_id, org_id, as_of=as_of)
    as_of_dt = parse_iso(as_of) if as_of else None

    # 找出 org_id 的整个子树节点集合
    subtree_ids: set[str] = set()
    for nid in nodes:
        if org_id in get_ancestors(nodes, nid):
            subtree_ids.add(nid)

    target_type = nodes[org_id]["node_type"]
    rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq ASC").fetchall()

    totals_by_ccy: dict[str, dict[str, Decimal]] = {}
    ccy_decimals: dict[str, int] = {}
    entries_out: list[dict] = []

    for r in rows:
        if period and r["period"] != period:
            continue
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue

        matched = False
        if target_type == "HQ":
            matched = True
        elif attr_mode == "OCCURRENCE":
            if (
                (r["store_id"] and r["store_id"] in subtree_ids)
                or (r["merchant_id"] and r["merchant_id"] in subtree_ids)
                or (r["agent_id"] and r["agent_id"] in subtree_ids)
            ):
                matched = True
        else:
            # CURRENT 归属视角：按门店或商家当前（as_of 时刻）在组织树中的父子归属判定
            st_id = r["store_id"]
            m_id = r["merchant_id"]
            a_id = r["agent_id"]
            if st_id and st_id in subtree_ids:
                matched = True
            elif not st_id and m_id and m_id in subtree_ids:
                matched = True
            elif not st_id and not m_id and a_id and a_id in subtree_ids:
                matched = True

        if not matched:
            continue

        ccy = r["currency"]
        ccy_decimals[ccy] = int(r["currency_decimals"])
        acc_t = totals_by_ccy.setdefault(ccy, {
            "merchant_delta": Decimal("0"),
            "platform_delta": Decimal("0"),
            "agent_delta": Decimal("0"),
            "rider_delta": Decimal("0"),
            "tax_delta": Decimal("0"),
            "customer_cash_delta": Decimal("0"),
        })
        acc_t["merchant_delta"] += Decimal(r["merchant_delta"])
        acc_t["platform_delta"] += Decimal(r["platform_delta"])
        acc_t["agent_delta"] += Decimal(r["agent_delta"])
        acc_t["rider_delta"] += Decimal(r["rider_delta"])
        acc_t["tax_delta"] += Decimal(r["tax_delta"])
        acc_t["customer_cash_delta"] += Decimal(r["customer_cash_delta"])

        entries_out.append({
            "entry_id": r["entry_id"],
            "order_id": r["order_id"],
            "entry_type": r["entry_type"],
            "period": r["period"],
            "currency": ccy,
            "store_id": r["store_id"],
            "merchant_id": r["merchant_id"],
            "agent_id": r["agent_id"],
            "rider_id": r["rider_id"],
            "merchant_delta": r["merchant_delta"],
            "platform_delta": r["platform_delta"],
            "agent_delta": r["agent_delta"],
            "rider_delta": r["rider_delta"],
            "tax_delta": r["tax_delta"],
            "customer_cash_delta": r["customer_cash_delta"],
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
            "explanation": r["explanation"],
        })

    formatted_totals = {}
    for ccy, dmap in totals_by_ccy.items():
        dec = ccy_decimals.get(ccy, 2)
        formatted_totals[ccy] = {k: fmt_dec(v, dec) for k, v in dmap.items()}

    return {
        "ok": True,
        "org_id": org_id,
        "attribution_mode": attr_mode,
        "entry_count": len(entries_out),
        "totals_by_currency": formatted_totals,
        "entries": entries_out,
    }


def get_rider_statement(conn: sqlite3.Connection, actor_id: str, rider_id: str, query: dict[str, str]) -> dict:
    as_of = query.get("as_of")
    period = query.get("period")
    ccy = (query.get("currency") or "").strip().upper()

    rider = get_rider_at(conn, rider_id, as_of=as_of) or get_rider_at(conn, rider_id)
    if not rider:
        raise AppError(404, "RIDER_NOT_FOUND", f"Rider not found: {rider_id}")

    check_actor_can_view_entity(conn, actor_id, rider_id, as_of=as_of)

    if not ccy:
        # 自动从骑手账户或所属国家规则推导币种
        ab = conn.execute("SELECT currency FROM account_balances WHERE entity_id = ? LIMIT 1", (rider_id,)).fetchone()
        if ab:
            ccy = ab["currency"]
        else:
            rl = conn.execute("SELECT settlement_currency FROM rules WHERE country = ? ORDER BY seq DESC LIMIT 1", (rider["country"],)).fetchone()
            ccy = rl["settlement_currency"] if rl else "EUR"

    decimals = infer_currency_decimals(conn, ccy)
    bal = get_account_balance(conn, "HQ", rider_id, {"currency": ccy, **({"as_of": as_of} if as_of else {})})

    as_of_dt = parse_iso(as_of) if as_of else None
    le_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE rider_id = ? AND currency = ? ORDER BY seq ASC",
        (rider_id, ccy),
    ).fetchall()

    total_earned = Decimal("0")
    completed_orders: set[str] = set()
    cancelled_comp_orders: set[str] = set()

    for r in le_rows:
        if period and r["period"] != period:
            continue
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        r_delta = Decimal(r["rider_delta"])
        total_earned += r_delta
        if r["entry_type"] == "SETTLEMENT" and r["order_id"]:
            completed_orders.add(r["order_id"])
        elif r["entry_type"] == "CANCELLATION" and r_delta > Decimal("0") and r["order_id"]:
            cancelled_comp_orders.add(r["order_id"])

    return {
        "ok": True,
        "rider_id": rider_id,
        "currency": ccy,
        "pending_balance": bal["pending_balance"],
        "settled_balance": bal["settled_balance"],
        "total_earned": fmt_dec(total_earned, decimals),
        "completed_orders_count": len(completed_orders),
        "cancelled_comp_count": len(cancelled_comp_orders),
    }


def get_merchant_invoice_preview(conn: sqlite3.Connection, actor_id: str, merchant_id: str, query: dict[str, str]) -> dict:
    period = (query.get("period") or "").strip()
    currency = (query.get("currency") or "").strip().upper()
    as_of = query.get("as_of")

    if not period or not currency:
        raise AppError(400, "MISSING_PARAMS", "period and currency are required")

    nodes = get_org_snapshot(conn, as_of=as_of)
    if merchant_id not in nodes:
        raise AppError(404, "MERCHANT_NOT_FOUND", f"Merchant not found: {merchant_id}")

    check_actor_can_view_entity(conn, actor_id, merchant_id, as_of=as_of)
    decimals = infer_currency_decimals(conn, currency)
    as_of_dt = parse_iso(as_of) if as_of else None

    le_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE merchant_id = ? AND period = ? AND currency = ? ORDER BY seq ASC",
        (merchant_id, period, currency),
    ).fetchall()

    gross_cust_paid = Decimal("0")
    order_tax_total = Decimal("0")
    net_merch_rev = Decimal("0")
    tax_by_cat: dict[str, Decimal] = {}

    for r in le_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        gross_cust_paid += Decimal(r["customer_cash_delta"])
        net_merch_rev += Decimal(r["merchant_delta"])
        if r["entry_type"] != "VALUE_ADDED_FEE":
            order_tax_total += Decimal(r["tax_delta"])

        tb_raw = r["tax_breakdown_json"] if "tax_breakdown_json" in r.keys() else ""
        tb = json.loads(tb_raw) if tb_raw else {}
        if tb:
            for ck, cv in tb.items():
                tax_by_cat[ck] = tax_by_cat.get(ck, Decimal("0")) + Decimal(str(cv))
        elif r["order_id"] and r["entry_type"] in ("SETTLEMENT", "CANCELLATION"):
            # 兼容 R1 升级前老库总账无 tax_breakdown_json 列数据的情况：从 orders 表回填！
            ord_r = conn.execute("SELECT tax_breakdown_json FROM orders WHERE order_id = ?", (r["order_id"],)).fetchone()
            if ord_r and ord_r["tax_breakdown_json"]:
                otb = json.loads(ord_r["tax_breakdown_json"])
                for ck, cv in otb.items():
                    tax_by_cat[ck] = tax_by_cat.get(ck, Decimal("0")) + Decimal(str(cv))

    vas_rows = conn.execute(
        "SELECT * FROM vas_charges WHERE merchant_id = ? AND period = ? AND currency = ?",
        (merchant_id, period, currency),
    ).fetchall()
    vas_ex = Decimal("0")
    vas_tax = Decimal("0")
    for vr in vas_rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(vr["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        vas_ex += Decimal(vr["amount_ex_tax"])
        vas_tax += Decimal(vr["tax_amount"])

    return {
        "ok": True,
        "merchant_id": merchant_id,
        "period": period,
        "currency": currency,
        "gross_customer_paid": fmt_dec(gross_cust_paid, decimals),
        "total_tax": fmt_dec(order_tax_total, decimals),
        "tax_by_category": {k: fmt_dec(v, decimals) for k, v in tax_by_cat.items()},
        "value_added_fees_ex_tax": fmt_dec(vas_ex, decimals),
        "value_added_tax": fmt_dec(vas_tax, decimals),
        "net_merchant_revenue": fmt_dec(net_merch_rev, decimals),
    }
