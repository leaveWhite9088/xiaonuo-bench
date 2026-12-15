# -*- coding: utf-8 -*-
"""五方守恒总账分录、封账期间自动寻址落账、T+N 担保释放与多资金池余额核算服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import check_stage_fault
from money import (
    ValidationError,
    ZERO,
    extract_period,
    fmt_amount,
    quantize_amount,
    to_sortable_ts,
)
from org_service import assert_can_access_entity, get_org_snapshot
from rule_service import get_currency_decimals


def _next_period(period: str) -> str:
    y, m = period.split("-")
    yi, mi = int(y), int(m)
    return f"{yi + 1:04d}-01" if mi == 12 else f"{yi:04d}-{mi + 1:02d}"


def _route_open_period(
    conn: sqlite3.Connection,
    country: str | None,
    natural_period: str,
    recorded_at_raw: str,
) -> str:
    """若自然归属会计月已关账，则自动顺延至 max(自然归属月, 系统记录月) 起的第一个未关账期间。"""
    if not country:
        return natural_period
    cc = country.upper()
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (cc, natural_period),
    ).fetchone()
    if row is None:
        return natural_period
    cand = max(natural_period, extract_period(recorded_at_raw))
    while conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (cc, cand),
    ).fetchone() is not None:
        cand = _next_period(cand)
    return cand


def record_ledger_entry(
    conn: sqlite3.Connection,
    *,
    entry_id: str,
    order_id: str,
    entry_type: str,
    period: str,
    currency: str,
    decimals: int,
    merchant_id: str,
    agent_id: str,
    rider_id: str | None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    occurred_at_raw: str,
    recorded_at_raw: str,
    explanation: str = "",
    comm_platform_delta: Decimal = ZERO,
    comm_agent_delta: Decimal = ZERO,
    gmv_delta: Decimal = ZERO,
    tax_breakdown: dict[str, Decimal] | None = None,
    is_released_direct: int = 0,
    vas_ex_tax: Decimal = ZERO,
    vas_tax: Decimal = ZERO,
    country: str | None = None,
    natural_period: str | None = None,
    rebate_delta: Decimal = ZERO,
    rebate_year: int | None = None,
) -> dict:
    """落盘单笔五方总账分录，强制断言五方守恒并自动路由规避已关账期间。"""
    m = quantize_amount(merchant_delta, decimals)
    p = quantize_amount(platform_delta, decimals)
    a = quantize_amount(agent_delta, decimals)
    r = quantize_amount(rider_delta, decimals)
    t = quantize_amount(tax_delta, decimals)
    c = quantize_amount(customer_cash_delta, decimals)

    if m + p + a + r + t != c:
        raise RuntimeError(
            f"Ledger conservation violated for {order_id}/{entry_id}: "
            f"{m} + {p} + {a} + {r} + {t} = {m + p + a + r + t} != {c}"
        )

    nat_p = natural_period or period
    routed_period = _route_open_period(conn, country, period, recorded_at_raw)

    occ_ts = to_sortable_ts(occurred_at_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)
    tax_bd_str = json.dumps(
        {k: fmt_amount(v, decimals) for k, v in (tax_breakdown or {}).items()},
        ensure_ascii=False,
    )

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta,
            tax_delta, customer_cash_delta,
            occurred_at, occurred_at_raw, recorded_at, recorded_at_raw, explanation,
            comm_platform_delta, comm_agent_delta, gmv_delta,
            tax_breakdown_json, is_released_direct, vas_ex_tax, vas_tax, country,
            natural_period, rebate_delta, rebate_year
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            order_id,
            entry_type,
            routed_period,
            currency,
            merchant_id,
            agent_id,
            rider_id,
            fmt_amount(m, decimals),
            fmt_amount(p, decimals),
            fmt_amount(a, decimals),
            fmt_amount(r, decimals),
            fmt_amount(t, decimals),
            fmt_amount(c, decimals),
            occ_ts,
            occurred_at_raw,
            rec_ts,
            recorded_at_raw,
            explanation,
            fmt_amount(comm_platform_delta, decimals),
            fmt_amount(comm_agent_delta, decimals),
            fmt_amount(gmv_delta, decimals),
            tax_bd_str,
            int(is_released_direct),
            fmt_amount(vas_ex_tax, decimals),
            fmt_amount(vas_tax, decimals),
            country,
            nat_p,
            fmt_amount(rebate_delta, decimals),
            rebate_year,
        ),
    )
    return {
        "entry_id": entry_id,
        "order_id": order_id,
        "entry_type": entry_type,
        "period": routed_period,
        "currency": currency,
        "merchant_id": merchant_id,
        "agent_id": agent_id,
        "rider_id": rider_id,
        "merchant_delta": fmt_amount(m, decimals),
        "platform_delta": fmt_amount(p, decimals),
        "agent_delta": fmt_amount(a, decimals),
        "rider_delta": fmt_amount(r, decimals),
        "tax_delta": fmt_amount(t, decimals),
        "customer_cash_delta": fmt_amount(c, decimals),
        "occurred_at": occurred_at_raw,
        "recorded_at": recorded_at_raw,
        "explanation": explanation,
    }


def release_settlements(conn: sqlite3.Connection, payload: dict) -> dict:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    release_until_raw = str(payload.get("release_until") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or release_until_raw).strip()

    if not release_id or not country or not release_until_raw:
        raise ValidationError("Missing required release fields")

    existing = conn.execute(
        "SELECT release_id, released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "release_id": existing["release_id"],
            "released_orders_count": int(existing["released_orders_count"]),
        }

    until_ts = to_sortable_ts(release_until_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    rows = conn.execute(
        """
        SELECT order_id FROM orders
        WHERE country = ? AND funds_stage = 'PENDING'
          AND release_eligible_at IS NOT NULL AND release_eligible_at <= ?
        ORDER BY order_id ASC
        """,
        (country, until_ts),
    ).fetchall()

    order_ids = [r["order_id"] for r in rows]
    for oid in order_ids:
        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED', released_at = ?, released_recorded_at = ?
            WHERE order_id = ?
            """,
            (until_ts, rec_ts, oid),
        )

    check_stage_fault("FAIL_MID_RELEASE")

    conn.execute(
        """
        INSERT INTO settlement_releases (
            release_id, country, release_until, recorded_at, released_orders_count
        ) VALUES (?, ?, ?, ?, ?)
        """,
        (release_id, country, until_ts, rec_ts, len(order_ids)),
    )
    return {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": len(order_ids),
    }


def compute_entity_balance_raw(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    as_of: str | None = None,
) -> dict[str, Decimal]:
    """内部核心余额计算器：返回多资金池 Decimal 字典，支持承债过户归属切换、冻结、提现与穿仓欠款。"""
    ccy = currency.strip().upper()
    as_of_ts = to_sortable_ts(as_of) if as_of else None

    snap = get_org_snapshot(conn, as_of=as_of)
    node = snap.get(entity_id)

    role = "RIDER"
    if entity_id in ("PLATFORM", "HQ") or (node and node["node_type"] == "HQ"):
        role = "PLATFORM"
    elif entity_id == "TAX":
        role = "TAX"
    elif node and node["node_type"] == "MERCHANT":
        role = "MERCHANT"
    elif node and node["node_type"] == "AGENT":
        role = "AGENT"
    elif node and node["node_type"] == "STORE":
        role = "STORE"

    pending_raw = ZERO
    settled_raw = ZERO

    if role != "STORE":
        params: list[str] = [ccy]
        as_of_clause = ""
        if as_of_ts:
            as_of_clause = "AND le.recorded_at <= ?"
            params.append(as_of_ts)

        if role == "PLATFORM":
            rows = conn.execute(
                f"""
                SELECT le.platform_delta AS delta, le.is_released_direct,
                       o.funds_stage, o.released_recorded_at
                FROM ledger_entries le
                LEFT JOIN orders o ON o.order_id = le.order_id
                WHERE le.currency = ? {as_of_clause}
                """,
                params,
            ).fetchall()
        elif role == "TAX":
            rows = conn.execute(
                f"""
                SELECT le.tax_delta AS delta, le.is_released_direct,
                       o.funds_stage, o.released_recorded_at
                FROM ledger_entries le
                LEFT JOIN orders o ON o.order_id = le.order_id
                WHERE le.currency = ? {as_of_clause}
                """,
                params,
            ).fetchall()
        elif role == "MERCHANT":
            # 支持 ASSUME_LIABILITIES 承债过户：当订单存在 settlement_merchant_id 且在 as_of 已生效时归属新商家
            params.extend([entity_id, entity_id])
            rows = conn.execute(
                f"""
                SELECT le.merchant_delta AS delta, le.merchant_id, le.entry_type, le.is_released_direct,
                       o.funds_stage, o.released_recorded_at,
                       o.settlement_merchant_id, o.transfer_recorded_at
                FROM ledger_entries le
                LEFT JOIN orders o ON o.order_id = le.order_id
                WHERE le.currency = ? {as_of_clause}
                  AND (le.merchant_id = ? OR o.settlement_merchant_id = ?)
                """,
                params,
            ).fetchall()
        elif role == "AGENT":
            params.extend([entity_id, entity_id])
            rows = conn.execute(
                f"""
                SELECT le.agent_delta AS delta, le.agent_id, le.entry_type, le.is_released_direct,
                       o.funds_stage, o.released_recorded_at,
                       o.settlement_agent_id, o.transfer_recorded_at
                FROM ledger_entries le
                LEFT JOIN orders o ON o.order_id = le.order_id
                WHERE le.currency = ? {as_of_clause}
                  AND (le.agent_id = ? OR o.settlement_agent_id = ?)
                """,
                params,
            ).fetchall()
        else:
            params.append(entity_id)
            rows = conn.execute(
                f"""
                SELECT le.rider_delta AS delta, le.is_released_direct,
                       o.funds_stage, o.released_recorded_at
                FROM ledger_entries le
                LEFT JOIN orders o ON o.order_id = le.order_id
                WHERE le.currency = ? {as_of_clause}
                  AND le.rider_id = ?
                """,
                params,
            ).fetchall()

        for row in rows:
            # 对于 MERCHANT / AGENT，处理承债过户在 as_of 时点的有效归属
            if role == "MERCHANT" and row["entry_type"] in ("SETTLEMENT", "CANCEL_SETTLEMENT"):
                tr_active = row["settlement_merchant_id"] is not None and (
                    as_of_ts is None
                    or (row["transfer_recorded_at"] is not None and row["transfer_recorded_at"] <= as_of_ts)
                )
                eff_owner = row["settlement_merchant_id"] if tr_active else row["merchant_id"]
                if eff_owner != entity_id:
                    continue
            elif role == "MERCHANT":
                if row["merchant_id"] != entity_id:
                    continue
            elif role == "AGENT" and row["entry_type"] in ("SETTLEMENT", "CANCEL_SETTLEMENT"):
                tr_active = row["settlement_agent_id"] is not None and (
                    as_of_ts is None
                    or (row["transfer_recorded_at"] is not None and row["transfer_recorded_at"] <= as_of_ts)
                )
                eff_owner = row["settlement_agent_id"] if tr_active else row["agent_id"]
                if eff_owner != entity_id:
                    continue
            elif role == "AGENT":
                if row["agent_id"] != entity_id:
                    continue

            d = Decimal(row["delta"])
            if int(row["is_released_direct"] or 0) == 1:
                settled_raw += d
                continue
            is_released = row["funds_stage"] == "RELEASED" and (
                as_of_ts is None
                or (row["released_recorded_at"] is not None and row["released_recorded_at"] <= as_of_ts)
            )
            if is_released:
                settled_raw += d
            else:
                pending_raw += d

    # 统计当前生效的争议冻结金额
    frozen_balance = ZERO
    if role == "MERCHANT":
        if as_of_ts:
            d_rows = conn.execute(
                """
                SELECT freeze_amount FROM disputes
                WHERE merchant_id = ? AND currency = ?
                  AND recorded_at <= ?
                  AND (resolved_recorded_at IS NULL OR resolved_recorded_at > ?)
                """,
                (entity_id, ccy, as_of_ts, as_of_ts),
            ).fetchall()
        else:
            d_rows = conn.execute(
                """
                SELECT freeze_amount FROM disputes
                WHERE merchant_id = ? AND currency = ? AND status = 'OPEN'
                """,
                (entity_id, ccy),
            ).fetchall()
        frozen_balance = sum((Decimal(r["freeze_amount"]) for r in d_rows), ZERO)

    # 统计提现中（pending_withdrawal）与已核销提现（withdrawn_total），退汇（RETURNED）退回已结算池
    withdrawn_total = ZERO
    pending_withdrawal = ZERO
    w_params: list[str] = [entity_id, ccy]
    w_as_of = ""
    if as_of_ts:
        w_as_of = "AND recorded_at <= ?"
        w_params.append(as_of_ts)
    w_rows = conn.execute(
        f"""
        SELECT amount, status, reconciled_recorded_at, returned_recorded_at
        FROM withdrawals
        WHERE entity_id = ? AND currency = ? {w_as_of}
        """,
        w_params,
    ).fetchall()

    for w in w_rows:
        amt = Decimal(w["amount"])
        if as_of_ts:
            if w["returned_recorded_at"] and w["returned_recorded_at"] <= as_of_ts:
                w_st = "RETURNED"
            elif w["reconciled_recorded_at"] and w["reconciled_recorded_at"] <= as_of_ts:
                w_st = "RECONCILED"
            else:
                w_st = "PENDING"
        else:
            w_st = w["status"]

        if w_st == "PENDING":
            pending_withdrawal += amt
        elif w_st == "RECONCILED":
            withdrawn_total += amt

    net_after_withdraw = settled_raw - withdrawn_total - pending_withdrawal
    if net_after_withdraw < ZERO:
        debt_balance = -net_after_withdraw
        settled_balance = max(ZERO, settled_raw)
        available_balance = ZERO
    else:
        debt_balance = ZERO
        settled_balance = max(ZERO, settled_raw)
        available_balance = max(ZERO, net_after_withdraw - frozen_balance)

    return {
        "pending_balance": pending_raw,
        "settled_balance": settled_balance,
        "frozen_balance": frozen_balance,
        "debt_balance": debt_balance,
        "withdrawn_total": withdrawn_total,
        "pending_withdrawal": pending_withdrawal,
        "available_balance": available_balance,
    }


def get_account_balance(
    conn: sqlite3.Connection,
    actor_id: str,
    entity_id: str,
    currency: str,
    as_of: str | None = None,
) -> dict:
    if not entity_id or not currency:
        raise ValidationError("entity_id and currency are required")
    ccy = currency.strip().upper()
    assert_can_access_entity(conn, actor_id, entity_id, as_of=as_of)

    decimals = get_currency_decimals(conn, ccy)
    pools = compute_entity_balance_raw(conn, entity_id, ccy, as_of=as_of)

    return {
        "ok": True,
        "entity_id": entity_id,
        "currency": ccy,
        "as_of": as_of,
        "pending_balance": fmt_amount(pools["pending_balance"], decimals),
        "settled_balance": fmt_amount(pools["settled_balance"], decimals),
        "frozen_balance": fmt_amount(pools["frozen_balance"], decimals),
        "debt_balance": fmt_amount(pools["debt_balance"], decimals),
        "withdrawn_total": fmt_amount(pools["withdrawn_total"], decimals),
        "pending_withdrawal": fmt_amount(pools["pending_withdrawal"], decimals),
        "available_balance": fmt_amount(pools["available_balance"], decimals),
    }
