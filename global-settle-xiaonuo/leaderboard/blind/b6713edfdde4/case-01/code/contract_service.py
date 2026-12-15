# -*- coding: utf-8 -*-
"""商家/门店专属协议覆盖、超额累进分段佣金计算与月度退单跌破阶梯清算回补服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from ledger_service import record_ledger_entry
from money import (
    ValidationError,
    ZERO,
    fmt_amount,
    quantize_amount,
    to_decimal,
    to_sortable_ts,
)
from org_service import get_org_snapshot
from rule_service import get_active_rule, get_rule_by_id

VALID_TARGET_TYPES = {"STORE", "MERCHANT"}


def override_contract(conn: sqlite3.Connection, payload: dict) -> dict:
    contract_id = str(payload.get("contract_id") or "").strip()
    target_id = str(payload.get("target_id") or "").strip()
    target_type = str(payload.get("target_type") or "").strip().upper()
    commission_tiers = payload.get("commission_tiers")
    settlement_delay_days = payload.get("settlement_delay_days")
    effective_from_raw = str(payload.get("effective_from") or "").strip()
    effective_to_raw = payload.get("effective_to")
    recorded_at_raw = str(payload.get("recorded_at") or effective_from_raw).strip()

    if not contract_id or not target_id or not effective_from_raw:
        raise ValidationError("Missing required contract override fields")
    if target_type not in VALID_TARGET_TYPES:
        raise ValidationError(f"Invalid target_type: {target_type}")
    if commission_tiers is not None and not isinstance(commission_tiers, list):
        raise ValidationError("commission_tiers must be a list")

    existing = conn.execute(
        "SELECT contract_id, target_id FROM contracts WHERE contract_id = ?",
        (contract_id,),
    ).fetchone()
    if existing:
        return {"ok": True, "contract_id": existing["contract_id"], "target_id": existing["target_id"]}

    eff_from_ts = to_sortable_ts(effective_from_raw)
    eff_to_ts = to_sortable_ts(str(effective_to_raw)) if effective_to_raw else None
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT INTO contracts (
            contract_id, target_id, target_type, commission_tiers_json,
            settlement_delay_days, effective_from, effective_from_raw,
            effective_to, effective_to_raw, recorded_at, recorded_at_raw
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            contract_id,
            target_id,
            target_type,
            json.dumps(commission_tiers if commission_tiers is not None else [], ensure_ascii=False),
            int(settlement_delay_days) if settlement_delay_days is not None else None,
            eff_from_ts,
            effective_from_raw,
            eff_to_ts,
            str(effective_to_raw) if effective_to_raw else None,
            rec_ts,
            recorded_at_raw,
        ),
    )
    return {"ok": True, "contract_id": contract_id, "target_id": target_id}


def _find_contract(
    conn: sqlite3.Connection,
    target_id: str,
    target_type: str,
    at: str,
    as_of: str | None = None,
) -> sqlite3.Row | None:
    at_ts = to_sortable_ts(at)
    clauses = [
        "target_id = ?",
        "target_type = ?",
        "effective_from <= ?",
        "(effective_to IS NULL OR ? < effective_to)",
    ]
    params: list[str] = [target_id, target_type, at_ts, at_ts]
    if as_of:
        clauses.append("recorded_at <= ?")
        params.append(to_sortable_ts(as_of))
    return conn.execute(
        f"""
        SELECT * FROM contracts
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_from DESC, recorded_at DESC, seq DESC
        LIMIT 1
        """,
        params,
    ).fetchone()


def resolve_effective_terms(
    conn: sqlite3.Connection,
    rule: dict,
    merchant_id: str,
    store_id: str | None,
    at: str,
    as_of: str | None = None,
) -> tuple[list[dict], int]:
    """按优先级 STORE 协议 > MERCHANT 协议 > 国家规则 解析有效佣金阶梯与担保天数。"""
    tiers = rule.get("commission_tiers") or []
    delay_days = int(rule.get("settlement_delay_days") or 0)

    merch_ctr = _find_contract(conn, merchant_id, "MERCHANT", at, as_of=as_of)
    if merch_ctr:
        m_tiers = json.loads(merch_ctr["commission_tiers_json"] or "[]")
        if m_tiers:
            tiers = m_tiers
        if merch_ctr["settlement_delay_days"] is not None:
            delay_days = int(merch_ctr["settlement_delay_days"])

    if store_id:
        store_ctr = _find_contract(conn, store_id, "STORE", at, as_of=as_of)
        if store_ctr:
            s_tiers = json.loads(store_ctr["commission_tiers_json"] or "[]")
            if s_tiers:
                tiers = s_tiers
            if store_ctr["settlement_delay_days"] is not None:
                delay_days = int(store_ctr["settlement_delay_days"])

    return tiers, delay_days


def compute_progressive_commission(
    tiers: list[dict],
    prev_gmv: Decimal,
    order_gmv: Decimal,
    decimals: int,
) -> tuple[Decimal, Decimal]:
    """超额累进分段抽成：对区间 [prev_gmv, prev_gmv + order_gmv) 逐段积分计算平台与代理佣金。"""
    if not tiers or order_gmv <= ZERO:
        return ZERO, ZERO

    start_gmv = max(ZERO, prev_gmv)
    end_gmv = start_gmv + order_gmv
    sorted_tiers = sorted(tiers, key=lambda t: to_decimal(t.get("min_gmv", "0"), "min_gmv"))

    raw_platform = ZERO
    raw_agent = ZERO
    for tier in sorted_tiers:
        t_min = to_decimal(tier.get("min_gmv", "0"), "min_gmv")
        t_max_raw = tier.get("max_gmv")
        t_max = to_decimal(t_max_raw, "max_gmv") if t_max_raw is not None else None
        p_rate = to_decimal(tier.get("platform_rate", "0"), "platform_rate")
        a_rate = to_decimal(tier.get("agent_rate", "0"), "agent_rate")

        ov_start = max(start_gmv, t_min)
        ov_end = min(end_gmv, t_max) if t_max is not None else end_gmv
        if ov_end > ov_start:
            slice_amt = ov_end - ov_start
            raw_platform += slice_amt * p_rate
            raw_agent += slice_amt * a_rate

    return quantize_amount(raw_platform, decimals), quantize_amount(raw_agent, decimals)


def _infer_r1_order_commissions(conn: sqlite3.Connection, order_row: sqlite3.Row) -> tuple[Decimal, Decimal]:
    """兼容第 1 轮历史老订单：当 orders 表未缓存佣金列时，从账本与配送费反推已计提佣金。"""
    decimals = int(order_row["currency_decimals"])
    fx_rate = Decimal(order_row["fx_rate_used"])
    delivery = json.loads(order_row["delivery_pricing_json"] or "{}")
    cust_deliv = quantize_amount(
        Decimal(str(delivery.get("customer_delivery_fee") or "0")) * fx_rate, decimals
    )
    le = conn.execute(
        "SELECT platform_delta, agent_delta, rider_delta FROM ledger_entries WHERE order_id = ? AND entry_type = 'SETTLEMENT'",
        (order_row["order_id"],),
    ).fetchone()
    if not le:
        return ZERO, ZERO
    p_net = Decimal(le["platform_delta"])
    a_net = Decimal(le["agent_delta"])
    r_net = Decimal(le["rider_delta"])
    # Round 1 无优惠券：platform_net = platform_comm + (cust_deliv - rider_net)
    p_comm = p_net - (cust_deliv - r_net)
    a_comm = a_net
    return p_comm, a_comm


def settle_monthly_brackets(conn: sqlite3.Connection, payload: dict) -> dict:
    """#25 月度超额累进阶梯清算回补：重算当月真实有效净成交额应缴佣金，与已入账佣金求差生成 ADJUSTMENT。"""
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    settled_at_raw = str(payload.get("settled_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or settled_at_raw).strip()

    if not settlement_id or not country or not period or not settled_at_raw:
        raise ValidationError("Missing required settle-brackets fields")

    existing = conn.execute(
        "SELECT * FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "settlement_id": existing["settlement_id"],
            "period": existing["period"],
            "adjusted_merchants_count": int(existing["adjusted_merchants_count"]),
            "adjustments": json.loads(existing["adjustments_json"] or "[]"),
        }

    rule = get_active_rule(conn, country, at=settled_at_raw)
    decimals = int(rule["currency_decimals"])
    currency = rule["settlement_currency"]

    # 查找该国家在该账期内有已完成订单的所有商家
    merch_rows = conn.execute(
        """
        SELECT DISTINCT merchant_id_at_occurrence AS merchant_id
        FROM orders
        WHERE country = ? AND settle_period = ? AND status = 'COMPLETED'
        ORDER BY merchant_id ASC
        """,
        (country, period),
    ).fetchall()

    snap = get_org_snapshot(conn)
    adjustments: list[dict] = []

    for mr in merch_rows:
        merchant_id = mr["merchant_id"]
        orders = conn.execute(
            """
            SELECT * FROM orders
            WHERE country = ? AND settle_period = ? AND status = 'COMPLETED'
              AND merchant_id_at_occurrence = ?
            ORDER BY settled_at ASC, order_id ASC
            """,
            (country, period, merchant_id),
        ).fetchall()

        total_effective_gmv = ZERO
        booked_p_comm = ZERO
        booked_a_comm = ZERO
        agent_id = orders[0]["agent_id_at_occurrence"]
        store_ids = set()

        for o in orders:
            store_ids.add(o["store_id"])
            orig_gmv = Decimal(
                o["commission_base_settled"]
                if o["commission_base_settled"] is not None
                else o["item_net_settled"]
            )
            # 扣减该订单所有售后退款冲减的 GMV
            ref_rows = conn.execute(
                "SELECT gmv_reversed FROM order_refunds WHERE order_id = ? AND status = 'APPLIED'",
                (o["order_id"],),
            ).fetchall()
            rev_gmv = sum((Decimal(rr["gmv_reversed"]) for rr in ref_rows), ZERO)
            eff_gmv = max(ZERO, orig_gmv - rev_gmv)
            total_effective_gmv += eff_gmv

            # 统计该订单已入账的净佣金（SETTLEMENT + REFUND）
            if o["platform_comm_settled"] is not None:
                p_c = Decimal(o["platform_comm_settled"])
                a_c = Decimal(o["agent_comm_settled"])
            else:
                p_c, a_c = _infer_r1_order_commissions(conn, o)
            booked_p_comm += p_c
            booked_a_comm += a_c

            ref_le_rows = conn.execute(
                """
                SELECT comm_platform_delta, comm_agent_delta FROM ledger_entries
                WHERE order_id = ? AND entry_type = 'REFUND'
                """,
                (o["order_id"],),
            ).fetchall()
            for rle in ref_le_rows:
                booked_p_comm += Decimal(rle["comm_platform_delta"])
                booked_a_comm += Decimal(rle["comm_agent_delta"])

        # 加上该商家该账期历史上已做过的阶梯 ADJUSTMENT 佣金变动（防重复多调）
        prev_adj_rows = conn.execute(
            """
            SELECT comm_platform_delta, comm_agent_delta FROM ledger_entries
            WHERE merchant_id = ? AND period = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
            """,
            (merchant_id, period, currency),
        ).fetchall()
        for pa in prev_adj_rows:
            booked_p_comm += Decimal(pa["comm_platform_delta"])
            booked_a_comm += Decimal(pa["comm_agent_delta"])

        # 若该商家下仅有一家门店，检查门店协议覆盖；否则以商家协议/国家规则为准
        single_store = next(iter(store_ids)) if len(store_ids) == 1 else None
        tiers, _ = resolve_effective_terms(conn, rule, merchant_id, single_store, at=settled_at_raw)
        true_p_comm, true_a_comm = compute_progressive_commission(tiers, ZERO, total_effective_gmv, decimals)

        delta_p = true_p_comm - booked_p_comm
        delta_a = true_a_comm - booked_a_comm
        delta_m = -(delta_p + delta_a)

        if delta_p != ZERO or delta_a != ZERO:
            if not agent_id:
                m_node = snap.get(merchant_id)
                agent_id = (m_node.get("parent_id") if m_node else None) or "HQ"

            record_ledger_entry(
                conn,
                entry_id=f"LE_BRK_{settlement_id}_{merchant_id}",
                order_id=f"BRK_{period}_{merchant_id}",
                entry_type="ADJUSTMENT",
                period=period,
                currency=currency,
                decimals=decimals,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=delta_m,
                platform_delta=delta_p,
                agent_delta=delta_a,
                rider_delta=ZERO,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                occurred_at_raw=settled_at_raw,
                recorded_at_raw=recorded_at_raw,
                explanation=f"Monthly progressive bracket true-up ({period})",
                comm_platform_delta=delta_p,
                comm_agent_delta=delta_a,
                is_released_direct=1,
                country=country,
            )
            adjustments.append(
                {
                    "merchant_id": merchant_id,
                    "currency": currency,
                    "delta_merchant_net": fmt_amount(delta_m, decimals),
                    "delta_platform_net": fmt_amount(delta_p, decimals),
                    "delta_agent_net": fmt_amount(delta_a, decimals),
                }
            )

    conn.execute(
        """
        INSERT INTO bracket_settlements (
            settlement_id, country, period, settled_at, recorded_at,
            adjusted_merchants_count, adjustments_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            settlement_id,
            country,
            period,
            to_sortable_ts(settled_at_raw),
            to_sortable_ts(recorded_at_raw),
            len(adjustments),
            json.dumps(adjustments, ensure_ascii=False),
        ),
    )

    return {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }
