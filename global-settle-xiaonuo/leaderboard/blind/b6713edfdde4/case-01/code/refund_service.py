# -*- coding: utf-8 -*-
"""多次部分售后退款（含乱序暂存、责任归属与零尾差累计轧差）及骑手异常补贴调整服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from contract_service import _infer_r1_order_commissions
from db import check_stage_fault
from ledger_service import record_ledger_entry
from money import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ONE,
    ValidationError,
    ZERO,
    extract_period,
    fmt_amount,
    fmt_rate,
    quantize_amount,
    to_decimal,
    to_optional_decimal,
    to_sortable_ts,
)
from org_service import (
    get_assumed_transfer_for_store,
    get_org_snapshot,
    is_ancestor_or_self,
    resolve_store_attribution,
)
from rule_service import get_rule_by_id, resolve_category_tax_rate

VALID_REFUND_REASONS = {
    "ORDER_ABORTED",
    "FOOD_QUALITY",
    "MISSING_ITEM",
    "MERCHANT_DELAY",
    "GOODWILL",
}
MERCHANT_FAULT_REASONS = {"FOOD_QUALITY", "MISSING_ITEM", "MERCHANT_DELAY"}


def _get_order_baseline(conn: sqlite3.Connection, order_row: sqlite3.Row) -> dict[str, Decimal]:
    """提取完单基准数值，无缝兼容第 1 轮历史老订单（新列为 NULL 时从账本与明细反推）。"""
    decimals = int(order_row["currency_decimals"])
    fx_rate = Decimal(order_row["fx_rate_used"])
    delivery = json.loads(order_row["delivery_pricing_json"] or "{}")

    set_le = conn.execute(
        "SELECT * FROM ledger_entries WHERE order_id = ? AND entry_type = 'SETTLEMENT'",
        (order_row["order_id"],),
    ).fetchone()
    if not set_le:
        raise ConflictError("ORDER_NOT_SETTLED")

    orig_c_paid = Decimal(
        order_row["customer_paid_settled"]
        if order_row["customer_paid_settled"] is not None
        else set_le["customer_cash_delta"]
    )
    orig_tax = Decimal(
        order_row["tax_settled_total"]
        if order_row["tax_settled_total"] is not None
        else set_le["tax_delta"]
    )
    orig_rider = Decimal(
        order_row["rider_settled"]
        if order_row["rider_settled"] is not None
        else set_le["rider_delta"]
    )
    orig_cust_deliv = Decimal(
        order_row["cust_delivery_settled"]
        if order_row["cust_delivery_settled"] is not None
        else fmt_amount(
            to_optional_decimal(delivery.get("customer_delivery_fee"), "customer_delivery_fee") * fx_rate,
            decimals,
        )
    )
    orig_gmv = Decimal(
        order_row["commission_base_settled"]
        if order_row["commission_base_settled"] is not None
        else order_row["item_net_settled"]
    )
    if order_row["platform_comm_settled"] is not None:
        orig_p_comm = Decimal(order_row["platform_comm_settled"])
        orig_a_comm = Decimal(order_row["agent_comm_settled"])
    else:
        orig_p_comm, orig_a_comm = _infer_r1_order_commissions(conn, order_row)

    orig_p_cpn = Decimal(order_row["platform_coupon_share"] or "0")
    orig_a_cpn = Decimal(order_row["agent_coupon_share"] or "0")
    orig_items_cust_paid = orig_c_paid - orig_cust_deliv

    return {
        "orig_c_paid": orig_c_paid,
        "orig_items_cust_paid": max(ZERO, orig_items_cust_paid),
        "orig_tax": orig_tax,
        "orig_rider": orig_rider,
        "orig_cust_deliv": orig_cust_deliv,
        "orig_gmv": orig_gmv,
        "orig_p_comm": orig_p_comm,
        "orig_a_comm": orig_a_comm,
        "orig_p_cpn": orig_p_cpn,
        "orig_a_cpn": orig_a_cpn,
    }


def _compute_refund_tax_by_lines(
    lines: list[dict],
    line_refunds: list[dict],
    refund_items_amt: Decimal,
    rule: dict,
    decimals: int,
    fx_rate: Decimal,
    orig_tax_bd: dict[str, Decimal],
    prev_tax_rev_bd: dict[str, Decimal],
    orig_items_cust_paid: Decimal,
    cum_items_ratio: Decimal,
) -> tuple[Decimal, dict[str, Decimal]]:
    """按明细行或累计比例计算本次应回冲的税额及品类税拆分（累计退满时精确清零）。"""
    rem_tax_bd: dict[str, Decimal] = {}
    for cat, val in orig_tax_bd.items():
        rem_tax_bd[cat] = val - prev_tax_rev_bd.get(cat, ZERO)
    rem_tax_total = sum(rem_tax_bd.values(), ZERO)

    if cum_items_ratio >= ONE or refund_items_amt <= ZERO:
        if cum_items_ratio >= ONE:
            return rem_tax_total, {k: v for k, v in rem_tax_bd.items() if v != ZERO}
        return ZERO, {}

    if line_refunds:
        line_map = {str(ln.get("line_id") or ""): ln for ln in lines}
        tax_mode = rule["tax_mode"]
        tax_rev: dict[str, Decimal] = {}
        total_t = ZERO
        for lr in line_refunds:
            lid = str(lr.get("line_id") or "")
            amt = quantize_amount(to_decimal(lr.get("refund_amount"), "refund_amount") * fx_rate, decimals)
            ln = line_map.get(lid)
            cat = str(ln.get("category") or "DEFAULT") if ln else "DEFAULT"
            rate = resolve_category_tax_rate(rule, cat)
            if rate == ZERO:
                t_i = ZERO
            elif tax_mode == "INCLUSIVE":
                net_i = quantize_amount(amt / (ONE + rate), decimals)
                t_i = amt - net_i
            else:
                t_i = quantize_amount(amt * rate, decimals)
            # 防止单品类税额超退
            cap_t = max(ZERO, rem_tax_bd.get(cat, ZERO) - tax_rev.get(cat, ZERO))
            if t_i > cap_t:
                t_i = cap_t
            tax_rev[cat] = tax_rev.get(cat, ZERO) + t_i
            total_t += t_i
        return total_t, tax_rev

    # 无明细行时按累计商品退还比例对各品类税执行累计轧差
    tax_rev = {}
    total_t = ZERO
    for cat, orig_v in orig_tax_bd.items():
        target_cum = quantize_amount(orig_v * cum_items_ratio, decimals)
        prev_v = prev_tax_rev_bd.get(cat, ZERO)
        delta_v = max(ZERO, min(orig_v - prev_v, target_cum - prev_v))
        if delta_v != ZERO:
            tax_rev[cat] = delta_v
            total_t += delta_v
    return total_t, tax_rev


def apply_refund_to_completed_order(
    conn: sqlite3.Connection,
    order_row: sqlite3.Row,
    payload: dict,
) -> dict:
    order_id = order_row["order_id"]
    decimals = int(order_row["currency_decimals"])
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    refunded_at_raw = str(payload.get("refunded_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or refunded_at_raw).strip()

    existing = conn.execute(
        "SELECT refund_id, status FROM order_refunds WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "refund_id": existing["refund_id"],
            "order_id": order_id,
            "duplicate": True,
            "status": existing["status"],
        }

    fx_raw = payload.get("fx_rate")
    fx_rate = to_decimal(fx_raw, "fx_rate") if fx_raw is not None and str(fx_raw).strip() else Decimal(order_row["fx_rate_used"])
    if fx_rate <= ZERO:
        raise ValidationError("fx_rate must be positive")

    total_refund = quantize_amount(
        to_decimal(payload.get("total_refund_to_customer"), "total_refund_to_customer") * fx_rate,
        decimals,
    )
    if total_refund <= ZERO:
        raise ValidationError("total_refund_to_customer must be positive")

    refund_deliv = quantize_amount(
        to_optional_decimal(payload.get("refund_delivery_amount"), "refund_delivery_amount", ZERO) * fx_rate,
        decimals,
    )
    if refund_deliv < ZERO or refund_deliv > total_refund:
        raise ValidationError("Invalid refund_delivery_amount")

    line_refunds = payload.get("line_refunds") or []
    if payload.get("refund_items_amount") is not None:
        refund_items = quantize_amount(
            to_decimal(payload.get("refund_items_amount"), "refund_items_amount") * fx_rate,
            decimals,
        )
    elif line_refunds:
        refund_items = sum(
            (quantize_amount(to_decimal(lr.get("refund_amount"), "refund_amount") * fx_rate, decimals) for lr in line_refunds),
            ZERO,
        )
    else:
        refund_items = total_refund - refund_deliv

    base = _get_order_baseline(conn, order_row)

    # 汇总历史已退金额与当前订单剩余五方净额
    prev_refs = conn.execute(
        "SELECT * FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
        (order_id,),
    ).fetchall()
    prev_ref_total = sum((Decimal(r["total_refund_to_customer"]) for r in prev_refs), ZERO)
    prev_ref_items = sum((Decimal(r["refund_items_amount"]) for r in prev_refs), ZERO)
    prev_ref_deliv = sum((Decimal(r["refund_delivery_amount"]) for r in prev_refs), ZERO)
    prev_ref_gmv = sum((Decimal(r["gmv_reversed"]) for r in prev_refs), ZERO)
    prev_tax_rev_bd: dict[str, Decimal] = {}
    for r in prev_refs:
        for k, v in json.loads(r["tax_reversed_json"] or "{}").items():
            prev_tax_rev_bd[k] = prev_tax_rev_bd.get(k, ZERO) + Decimal(str(v))

    if prev_ref_total + total_refund > base["orig_c_paid"]:
        raise ConflictError("OVER_REFUND")

    # 当前账本累计净额（包含 SETTLEMENT、之前 REFUND，不含 DELIVERY_ADJUSTMENT 以免干扰原单全退归零）
    le_rows = conn.execute(
        """
        SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
               customer_cash_delta, comm_platform_delta, comm_agent_delta, entry_type
        FROM ledger_entries WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'REFUND')
        """,
        (order_id,),
    ).fetchall()
    cur_m = sum((Decimal(r["merchant_delta"]) for r in le_rows), ZERO)
    cur_p = sum((Decimal(r["platform_delta"]) for r in le_rows), ZERO)
    cur_a = sum((Decimal(r["agent_delta"]) for r in le_rows), ZERO)
    cur_r = sum((Decimal(r["rider_delta"]) for r in le_rows), ZERO)
    cur_t = sum((Decimal(r["tax_delta"]) for r in le_rows), ZERO)
    cur_c = sum((Decimal(r["customer_cash_delta"]) for r in le_rows), ZERO)

    prev_rev_p_comm = sum(
        (Decimal(r["comm_platform_delta"]) for r in le_rows if r["entry_type"] == "REFUND"),
        ZERO,
    )
    prev_rev_a_comm = sum(
        (Decimal(r["comm_agent_delta"]) for r in le_rows if r["entry_type"] == "REFUND"),
        ZERO,
    )

    rule = get_rule_by_id(conn, order_row["rule_id_used"])
    orig_tax_bd = {k: Decimal(str(v)) for k, v in json.loads(order_row["tax_breakdown_json"] or "{}").items()}
    lines = json.loads(order_row["lines_json"] or "[]")

    comm_p_delta = ZERO
    comm_a_delta = ZERO
    gmv_reversed = ZERO
    tax_rev_bd: dict[str, Decimal] = {}

    if reason == "GOODWILL":
        # 平台关怀赔付：全额由平台承担，不动商家、代理、骑手与税款
        m_delta = ZERO
        p_delta = -total_refund
        a_delta = ZERO
        r_delta = ZERO
        t_delta = ZERO
        c_delta = -total_refund

    elif reason == "ORDER_ABORTED" and prev_ref_total + total_refund == base["orig_c_paid"]:
        # 履约中止且累计退满 100%：严格精确轧差归零，杜绝 ±1 分舍入残留
        m_delta = -cur_m
        p_delta = -cur_p
        a_delta = -cur_a
        r_delta = -cur_r
        t_delta = -cur_t
        c_delta = -cur_c
        comm_p_delta = -(base["orig_p_comm"] + prev_rev_p_comm)
        comm_a_delta = -(base["orig_a_comm"] + prev_rev_a_comm)
        gmv_reversed = max(ZERO, base["orig_gmv"] - prev_ref_gmv)
        for cat, orig_v in orig_tax_bd.items():
            rem = orig_v - prev_tax_rev_bd.get(cat, ZERO)
            if rem != ZERO:
                tax_rev_bd[cat] = rem

    else:
        # 部分退单（ORDER_ABORTED 部分退 或 商家责任 FOOD_QUALITY/MISSING_ITEM/MERCHANT_DELAY）
        orig_items_base = base["orig_items_cust_paid"]
        cum_items_ref = prev_ref_items + refund_items
        cum_items_ratio = (
            min(ONE, cum_items_ref / orig_items_base) if orig_items_base > ZERO else ZERO
        )

        # 税额回冲
        if payload.get("refund_tax_amount") is not None:
            this_tax_ref = quantize_amount(
                to_decimal(payload.get("refund_tax_amount"), "refund_tax_amount") * fx_rate,
                decimals,
            )
            # 按剩余税额占比分摊品类
            rem_t_total = sum((v - prev_tax_rev_bd.get(k, ZERO) for k, v in orig_tax_bd.items()), ZERO)
            if rem_t_total > ZERO:
                alloc = ZERO
                cats = list(orig_tax_bd.keys())
                for cat in cats:
                    rem_c = orig_tax_bd[cat] - prev_tax_rev_bd.get(cat, ZERO)
                    part = quantize_amount(this_tax_ref * rem_c / rem_t_total, decimals)
                    tax_rev_bd[cat] = part
                    alloc += part
                diff_t = this_tax_ref - alloc
                if diff_t != ZERO and cats:
                    tax_rev_bd[cats[0]] += diff_t
        else:
            this_tax_ref, tax_rev_bd = _compute_refund_tax_by_lines(
                lines,
                line_refunds,
                refund_items,
                rule,
                decimals,
                fx_rate,
                orig_tax_bd,
                prev_tax_rev_bd,
                orig_items_base,
                cum_items_ratio,
            )

        # 有效 GMV 与佣金累计轧差回冲
        target_cum_gmv_rev = quantize_amount(base["orig_gmv"] * cum_items_ratio, decimals)
        gmv_reversed = max(ZERO, min(base["orig_gmv"] - prev_ref_gmv, target_cum_gmv_rev - prev_ref_gmv))

        target_cum_p_comm_rev = quantize_amount(base["orig_p_comm"] * cum_items_ratio, decimals)
        target_cum_a_comm_rev = quantize_amount(base["orig_a_comm"] * cum_items_ratio, decimals)
        comm_p_delta = -(target_cum_p_comm_rev - (-prev_rev_p_comm))
        comm_a_delta = -(target_cum_a_comm_rev - (-prev_rev_a_comm))

        # 骑手配送费：ORDER_ABORTED 按运费退还比例同步扣回；商家餐损/漏发/超时骑手一分不扣
        if reason == "ORDER_ABORTED" and base["orig_cust_deliv"] > ZERO:
            cum_deliv_ratio = min(ONE, (prev_ref_deliv + refund_deliv) / base["orig_cust_deliv"])
            target_cum_rider_rev = quantize_amount(base["orig_rider"] * cum_deliv_ratio, decimals)
            already_rider_rev = base["orig_rider"] - cur_r
            r_delta = -(target_cum_rider_rev - already_rider_rev)
            # 平台配送补贴差额同步按比例回冲
            orig_deliv_diff = base["orig_cust_deliv"] - base["orig_rider"]
            target_deliv_diff_rev = quantize_amount(orig_deliv_diff * cum_deliv_ratio, decimals)
            prev_deliv_ratio = min(ONE, prev_ref_deliv / base["orig_cust_deliv"])
            prev_deliv_diff_rev = quantize_amount(orig_deliv_diff * prev_deliv_ratio, decimals)
            deliv_diff_delta = -(target_deliv_diff_rev - prev_deliv_diff_rev)
        else:
            r_delta = ZERO
            deliv_diff_delta = ZERO

        # 平台与代理补贴券按商品退还比例回冲（减少平台与代理的净负补贴即增加正数回冲）
        prev_items_ratio = min(ONE, prev_ref_items / orig_items_base) if orig_items_base > ZERO else ZERO
        p_cpn_rev = quantize_amount(base["orig_p_cpn"] * cum_items_ratio, decimals) - quantize_amount(
            base["orig_p_cpn"] * prev_items_ratio, decimals
        )
        a_cpn_rev = quantize_amount(base["orig_a_cpn"] * cum_items_ratio, decimals) - quantize_amount(
            base["orig_a_cpn"] * prev_items_ratio, decimals
        )

        p_delta = comm_p_delta + deliv_diff_delta + p_cpn_rev
        a_delta = comm_a_delta + a_cpn_rev
        t_delta = -this_tax_ref
        c_delta = -total_refund
        # 商家吸收配送费退款窟窿（商家责场景）及极微小舍入残差，确保五方严格守恒
        m_delta = c_delta - p_delta - a_delta - r_delta - t_delta

    period = extract_period(refunded_at_raw)
    ref_ts = to_sortable_ts(refunded_at_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT INTO order_refunds (
            refund_id, event_id, order_id, reason, line_refunds_json,
            refund_items_amount, refund_delivery_amount, refund_tax_amount,
            total_refund_to_customer, fx_rate_used, status,
            refunded_at, refunded_at_raw, recorded_at, recorded_at_raw,
            gmv_reversed, tax_reversed_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPLIED', ?, ?, ?, ?, ?, ?)
        """,
        (
            refund_id,
            event_id,
            order_id,
            reason,
            json.dumps(line_refunds, ensure_ascii=False),
            fmt_amount(refund_items, decimals),
            fmt_amount(refund_deliv, decimals),
            fmt_amount(-t_delta, decimals),
            fmt_amount(total_refund, decimals),
            fmt_rate(fx_rate, 4),
            ref_ts,
            refunded_at_raw,
            rec_ts,
            recorded_at_raw,
            fmt_amount(gmv_reversed, decimals),
            json.dumps({k: fmt_amount(v, decimals) for k, v in tax_rev_bd.items()}, ensure_ascii=False),
        ),
    )

    check_stage_fault("FAIL_MID_REFUND")

    # 承债过户（ASSUME_LIABILITIES）生效后针对历史老单的售后退款，商家与代理责任改由新商家承担
    assumed = get_assumed_transfer_for_store(conn, order_row["store_id"], at=refunded_at_raw)
    ref_merchant_id = assumed["new_merchant_id"] if assumed else order_row["merchant_id_at_occurrence"]
    ref_agent_id = assumed["new_agent_id"] if assumed else order_row["agent_id_at_occurrence"]

    # 退款跟随原单资金阶段（若原单在 PENDING 则冲减 PENDING；若原单已 RELEASED 则冲减 SETTLED/产生 DEBT）
    neg_tax_bd = {k: -v for k, v in tax_rev_bd.items()}
    record_ledger_entry(
        conn,
        entry_id=f"LE_REF_{refund_id}",
        order_id=order_id,
        entry_type="REFUND",
        period=period,
        currency=order_row["settlement_currency"],
        decimals=decimals,
        merchant_id=ref_merchant_id,
        agent_id=ref_agent_id,
        rider_id=order_row["rider_id"],
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=t_delta,
        customer_cash_delta=c_delta,
        occurred_at_raw=refunded_at_raw,
        recorded_at_raw=recorded_at_raw,
        explanation=f"After-sales refund ({reason})",
        comm_platform_delta=comm_p_delta,
        comm_agent_delta=comm_a_delta,
        gmv_delta=-gmv_reversed,
        tax_breakdown=neg_tax_bd,
        is_released_direct=0,
        country=order_row["country"],
    )

    return {
        "ok": True,
        "refund_id": refund_id,
        "order_id": order_id,
        "duplicate": False,
        "status": "APPLIED",
    }


def create_refund(conn: sqlite3.Connection, order_id: str, payload: dict) -> tuple[int, dict]:
    event_id = str(payload.get("event_id") or "").strip()
    refund_id = str(payload.get("refund_id") or "").strip()
    reason = str(payload.get("reason") or "").strip().upper()
    refunded_at_raw = str(payload.get("refunded_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or refunded_at_raw).strip()

    if not event_id or not refund_id or not refunded_at_raw:
        raise ValidationError("Missing required refund fields")
    if reason not in VALID_REFUND_REASONS:
        raise ValidationError(f"Invalid refund reason: {reason}")
    if to_decimal(payload.get("total_refund_to_customer"), "total_refund_to_customer") <= ZERO:
        raise ValidationError("total_refund_to_customer must be positive")

    # 幂等检查
    existing = conn.execute(
        "SELECT refund_id, status FROM order_refunds WHERE refund_id = ? OR event_id = ?",
        (refund_id, event_id),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "refund_id": existing["refund_id"],
            "order_id": order_id,
            "duplicate": True,
            "status": existing["status"],
        }

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row or order_row["status"] == "CREATED":
        # 乱序早于建单或完单到达：暂存等待完单后自动依序回冲
        existing_pend = conn.execute(
            "SELECT refund_id FROM pending_refund_events WHERE refund_id = ? OR event_id = ?",
            (refund_id, event_id),
        ).fetchone()
        if existing_pend:
            return 200, {
                "ok": True,
                "refund_id": existing_pend["refund_id"],
                "order_id": order_id,
                "duplicate": True,
                "status": "PENDING_ORDER",
            }
        conn.execute(
            """
            INSERT INTO pending_refund_events (event_id, refund_id, order_id, payload_json, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_id, refund_id, order_id, json.dumps(payload, ensure_ascii=False), to_sortable_ts(recorded_at_raw)),
        )
        return 202, {
            "ok": True,
            "refund_id": refund_id,
            "order_id": order_id,
            "duplicate": False,
            "status": "PENDING_ORDER",
        }

    if order_row["status"] == "CANCELLED":
        raise ConflictError("ORDER_ALREADY_CANCELLED")

    return 200, apply_refund_to_completed_order(conn, order_row, payload)


def drain_pending_refunds(conn: sqlite3.Connection, order_id: str) -> None:
    """订单完单后，自动按到达顺序回冲所有暂存的乱序售后退款事件。"""
    rows = conn.execute(
        """
        SELECT seq, payload_json FROM pending_refund_events
        WHERE order_id = ? AND applied = 0
        ORDER BY seq ASC
        """,
        (order_id,),
    ).fetchall()
    for row in rows:
        order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        apply_refund_to_completed_order(conn, order_row, json.loads(row["payload_json"]))
        conn.execute("UPDATE pending_refund_events SET applied = 1 WHERE seq = ?", (row["seq"],))


def list_order_refunds(
    conn: sqlite3.Connection,
    actor_id: str,
    order_id: str,
    as_of: str | None = None,
) -> dict:
    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        raise NotFoundError(f"Order not found: {order_id}")

    snap = get_org_snapshot(conn, as_of=as_of)
    cur_merchant, cur_agent = resolve_store_attribution(conn, order_row["store_id"], at=None, as_of=as_of)
    allowed = (
        actor_id == "HQ"
        or actor_id == order_row["rider_id"]
        or is_ancestor_or_self(snap, actor_id, order_row["store_id"])
        or is_ancestor_or_self(snap, actor_id, order_row["merchant_id_at_occurrence"])
        or is_ancestor_or_self(snap, actor_id, order_row["agent_id_at_occurrence"])
        or is_ancestor_or_self(snap, actor_id, cur_merchant)
        or is_ancestor_or_self(snap, actor_id, cur_agent)
    )
    if not allowed:
        raise ForbiddenError("FORBIDDEN")

    decimals = int(order_row["currency_decimals"])
    params: list[str] = [order_id]
    as_of_clause = ""
    if as_of:
        as_of_clause = "AND recorded_at <= ?"
        params.append(to_sortable_ts(as_of))

    rows = conn.execute(
        f"""
        SELECT refund_id, reason, total_refund_to_customer, status, refunded_at_raw
        FROM order_refunds
        WHERE order_id = ? {as_of_clause}
        ORDER BY seq ASC
        """,
        params,
    ).fetchall()

    total = sum((Decimal(r["total_refund_to_customer"]) for r in rows), ZERO)
    refunds_list = [
        {
            "refund_id": r["refund_id"],
            "reason": r["reason"],
            "total_refund_to_customer": r["total_refund_to_customer"],
            "status": r["status"],
            "refunded_at": r["refunded_at_raw"],
        }
        for r in rows
    ]
    return {
        "ok": True,
        "order_id": order_id,
        "refund_count": len(refunds_list),
        "refunded_total": fmt_amount(total, decimals),
        "refunds": refunds_list,
    }


def adjust_delivery(conn: sqlite3.Connection, order_id: str, payload: dict) -> dict:
    adjustment_id = str(payload.get("adjustment_id") or "").strip()
    extra = to_decimal(payload.get("extra_rider_payout"), "extra_rider_payout")
    p_ratio = to_decimal(payload.get("platform_share_ratio"), "platform_share_ratio")
    a_ratio = to_decimal(payload.get("agent_share_ratio"), "agent_share_ratio")
    reason = str(payload.get("reason") or "")
    occurred_at_raw = str(payload.get("occurred_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or occurred_at_raw).strip()

    if not adjustment_id or not occurred_at_raw:
        raise ValidationError("Missing required delivery adjustment fields")
    if extra <= ZERO:
        raise ValidationError("extra_rider_payout must be positive")
    if p_ratio < ZERO or a_ratio < ZERO or p_ratio + a_ratio != ONE:
        raise ValidationError("platform_share_ratio + agent_share_ratio must equal 1")

    existing = conn.execute(
        "SELECT adjustment_id, order_id FROM delivery_adjustments WHERE adjustment_id = ?",
        (adjustment_id,),
    ).fetchone()
    if existing:
        return {"ok": True, "adjustment_id": existing["adjustment_id"], "order_id": existing["order_id"]}

    order_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    if not order_row:
        raise NotFoundError(f"Order not found: {order_id}")
    if order_row["status"] != "COMPLETED":
        raise ConflictError("ORDER_NOT_COMPLETED")

    decimals = int(order_row["currency_decimals"])
    extra_q = quantize_amount(extra, decimals)
    agent_share = quantize_amount(extra_q * a_ratio, decimals)
    platform_share = extra_q - agent_share

    conn.execute(
        """
        INSERT INTO delivery_adjustments (
            adjustment_id, order_id, extra_rider_payout,
            platform_share_ratio, agent_share_ratio, reason, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            adjustment_id,
            order_id,
            fmt_amount(extra_q, decimals),
            str(p_ratio),
            str(a_ratio),
            reason,
            to_sortable_ts(occurred_at_raw),
            to_sortable_ts(recorded_at_raw),
        ),
    )

    period = extract_period(occurred_at_raw)
    record_ledger_entry(
        conn,
        entry_id=f"LE_DADJ_{adjustment_id}",
        order_id=order_id,
        entry_type="DELIVERY_ADJUSTMENT",
        period=period,
        currency=order_row["settlement_currency"],
        decimals=decimals,
        merchant_id=order_row["merchant_id_at_occurrence"],
        agent_id=order_row["agent_id_at_occurrence"],
        rider_id=order_row["rider_id"],
        merchant_delta=ZERO,
        platform_delta=-platform_share,
        agent_delta=-agent_share,
        rider_delta=extra_q,
        tax_delta=ZERO,
        customer_cash_delta=ZERO,
        occurred_at_raw=occurred_at_raw,
        recorded_at_raw=recorded_at_raw,
        explanation=f"Extra rider delivery adjustment: {reason}",
        is_released_direct=0,
        country=order_row["country"],
    )

    return {"ok": True, "adjustment_id": adjustment_id, "order_id": order_id}
