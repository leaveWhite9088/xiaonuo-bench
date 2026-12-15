# -*- coding: utf-8 -*-
"""资金释放、账户多池余额、争议仲裁、增值扣费、欠款追偿与月度阶梯回补模块。"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault, get_actor_id
from money import ONE, ZERO, fmt_amount, parse_decimal, parse_ts, quantize_amount, ts_le
from orders import insert_ledger_entry
from orgs import can_actor_view_entity, resolve_liability_owner, resolve_org_snapshot
from periods import resolve_open_period
from rules import calc_total_progressive_commission, get_currency_decimals, resolve_effective_terms, resolve_rule


_IMMEDIATE_SETTLED_ENTRY_TYPES = {"DISPUTE_PENALTY", "VAS_CHARGE", "ADJUSTMENT", "BANK_RETURN_FEE"}


def _compute_entity_balances(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    as_of: str | None = None,
) -> dict[str, Decimal]:
    """从总账与争议表精确推导实体的 (pending, settled, frozen, debt, available)。"""
    if entity_id == "PLATFORM":
        rows = conn.execute(
            """
            SELECT le.platform_delta AS delta, le.entry_type, le.recorded_at AS le_rec,
                   o.funds_stage, o.release_recorded_at
            FROM ledger_entries le
            LEFT JOIN orders o ON o.order_id = le.order_id
            WHERE le.currency = ?
            ORDER BY le.id ASC
            """,
            (currency,),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT
                CASE
                    WHEN COALESCE(o.merchant_id_liability, le.merchant_id) = ? THEN le.merchant_delta
                    WHEN COALESCE(o.agent_id_liability, le.agent_id) = ? THEN le.agent_delta
                    WHEN le.rider_id = ? THEN le.rider_delta
                    ELSE '0'
                END AS delta,
                le.entry_type,
                le.recorded_at AS le_rec,
                o.funds_stage, o.release_recorded_at
            FROM ledger_entries le
            LEFT JOIN orders o ON o.order_id = le.order_id
            WHERE le.currency = ? AND (
                COALESCE(o.merchant_id_liability, le.merchant_id) = ?
                OR COALESCE(o.agent_id_liability, le.agent_id) = ?
                OR le.rider_id = ?
            )
            ORDER BY le.id ASC
            """,
            (entity_id, entity_id, entity_id, currency, entity_id, entity_id, entity_id),
        ).fetchall()

    pending_bal = ZERO
    settled_bal = ZERO
    for r in rows:
        if as_of is not None and not ts_le(r["le_rec"], as_of):
            continue
        delta = parse_decimal(r["delta"], "delta")
        if r["entry_type"] in _IMMEDIATE_SETTLED_ENTRY_TYPES or r["funds_stage"] is None:
            is_released = True
        else:
            is_released = r["funds_stage"] == "RELEASED"
            if is_released and as_of is not None and r["release_recorded_at"]:
                is_released = ts_le(r["release_recorded_at"], as_of)
        if is_released:
            settled_bal += delta
        else:
            pending_bal += delta

    # 冻结金额（仅统计 OPEN 状态争议）
    disp_rows = conn.execute(
        "SELECT freeze_amount, status, recorded_at, resolve_recorded_at FROM disputes WHERE merchant_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchall()
    frozen_bal = ZERO
    for dr in disp_rows:
        if as_of is not None and not ts_le(dr["recorded_at"], as_of):
            continue
        is_open = dr["status"] == "OPEN"
        if not is_open and as_of is not None and dr["resolve_recorded_at"]:
            if not ts_le(dr["resolve_recorded_at"], as_of):
                is_open = True
        if is_open:
            frozen_bal += parse_decimal(dr["freeze_amount"], "freeze_amount")

    # 提现中与已提现本金
    wd_rows = conn.execute(
        "SELECT amount, status, recorded_at, reconciled_at, returned_at FROM withdrawals WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchall()
    withdrawn_total = ZERO
    pending_wd = ZERO
    for wr in wd_rows:
        if as_of is not None and not ts_le(wr["recorded_at"], as_of):
            continue
        st = wr["status"]
        if st == "RETURNED" and (as_of is None or (wr["returned_at"] and ts_le(wr["returned_at"], as_of))):
            continue
        if st == "RECONCILED" and (as_of is None or (wr["reconciled_at"] and ts_le(wr["reconciled_at"], as_of))):
            withdrawn_total += parse_decimal(wr["amount"], "wd_amt")
        else:
            pending_wd += parse_decimal(wr["amount"], "wd_amt")

    net_after_wd = settled_bal - withdrawn_total - pending_wd
    if net_after_wd < ZERO:
        debt_bal = -net_after_wd
        settled_out = ZERO
        available_bal = ZERO
    else:
        debt_bal = ZERO
        settled_out = settled_bal
        available_bal = max(ZERO, net_after_wd - frozen_bal)

    return {
        "pending": pending_bal,
        "settled": settled_out,
        "frozen": frozen_bal,
        "debt": debt_bal,
        "withdrawn": withdrawn_total,
        "pending_wd": pending_wd,
        "available": available_bal,
        "raw_settled": settled_bal,
    }


def release_settlements(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    release_until = str(payload.get("release_until") or "").strip()
    recorded_at = str(payload.get("recorded_at") or release_until).strip()

    if not release_id or not country or not release_until:
        return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}

    existing = conn.execute(
        "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": int(existing["released_orders_count"]),
        }

    until_dt = parse_ts(release_until)
    assert until_dt is not None

    rows = conn.execute(
        """
        SELECT order_id, occurred_at, settlement_delay_days
        FROM orders
        WHERE country = ? AND status IN ('COMPLETED', 'CANCELLED') AND funds_stage = 'PENDING'
        ORDER BY order_id ASC
        """,
        (country,),
    ).fetchall()

    to_release: list[str] = []
    for r in rows:
        occ_dt = parse_ts(r["occurred_at"])
        if occ_dt is None:
            continue
        delay = int(r["settlement_delay_days"] or 0)
        if occ_dt + timedelta(days=delay) <= until_dt:
            to_release.append(r["order_id"])

    for oid in to_release:
        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED', release_id = ?, released_at = ?, release_recorded_at = ?
            WHERE order_id = ?
            """,
            (release_id, release_until, recorded_at, oid),
        )

    conn.execute(
        "INSERT INTO settlement_releases (release_id, country, release_until, recorded_at, released_orders_count) "
        "VALUES (?, ?, ?, ?, ?)",
        (release_id, country, release_until, recorded_at, len(to_release)),
    )
    return 200, {"ok": True, "release_id": release_id, "released_orders_count": len(to_release)}


def get_account_balance(conn: sqlite3.Connection, entity_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    currency = (query.get("currency") or "").strip().upper()

    actor_id = get_actor_id()
    if not can_actor_view_entity(conn, actor_id, entity_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    if not currency:
        row = conn.execute(
            "SELECT currency FROM ledger_entries WHERE merchant_id = ? OR agent_id = ? OR rider_id = ? LIMIT 1",
            (entity_id, entity_id, entity_id),
        ).fetchone()
        currency = row["currency"] if row else "EUR"

    decimals = get_currency_decimals(conn, currency)
    bal = _compute_entity_balances(conn, entity_id, currency, as_of=as_of)

    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_amount(bal["pending"], decimals),
        "settled_balance": fmt_amount(bal["settled"], decimals),
        "frozen_balance": fmt_amount(bal["frozen"], decimals),
        "debt_balance": fmt_amount(bal["debt"], decimals),
        "withdrawn_total": fmt_amount(bal["withdrawn"], decimals),
        "pending_withdrawal": fmt_amount(bal["pending_wd"], decimals),
        "available_balance": fmt_amount(bal["available"], decimals),
    }


def open_dispute(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    order_id = str(payload.get("order_id") or "").strip() or None
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    opened_at = str(payload.get("opened_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or opened_at).strip()
    try:
        freeze_amount = parse_decimal(payload.get("freeze_amount"), "freeze_amount")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_FREEZE_AMOUNT", "detail": str(exc)}

    if not dispute_id or not merchant_id or not currency or freeze_amount < ZERO:
        return 400, {"ok": False, "error": "INVALID_DISPUTE_PAYLOAD"}

    decimals = get_currency_decimals(conn, currency)
    existing = conn.execute("SELECT status, freeze_amount FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": existing["status"],
            "frozen_amount": existing["freeze_amount"] if existing["status"] == "OPEN" else fmt_amount(ZERO, decimals),
        }

    snapshot = resolve_org_snapshot(conn)
    m_node = snapshot.get(merchant_id)
    agent_id = m_node["parent_id"] if m_node else None
    if agent_id is None and order_id:
        ord_row = conn.execute("SELECT agent_id_at_occurrence FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_row:
            agent_id = ord_row["agent_id_at_occurrence"]

    freeze_q = quantize_amount(freeze_amount, decimals)
    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, agent_id, currency,
            freeze_amount, status, opened_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, 'OPEN', ?, ?)
        """,
        (dispute_id, order_id, merchant_id, agent_id, currency, fmt_amount(freeze_q, decimals), opened_at, recorded_at),
    )
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_amount(freeze_q, decimals),
    }


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    verdict = str(payload.get("verdict") or "").strip().upper()
    occurred_at = str(payload.get("occurred_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or occurred_at).strip()
    if verdict not in {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}:
        return 400, {"ok": False, "error": "INVALID_VERDICT"}

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}
    if disp["status"] == "RESOLVED":
        return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": disp["verdict"]}

    decimals = get_currency_decimals(conn, disp["currency"])
    penalty_total = quantize_amount(parse_decimal(payload.get("penalty_total", "0"), "penalty_total"), decimals)
    m_ratio = parse_decimal(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")

    conn.execute(
        """
        UPDATE disputes SET
            status = 'RESOLVED', verdict = ?, penalty_total = ?,
            merchant_penalty_ratio = ?, resolved_at = ?, resolve_recorded_at = ?
        WHERE dispute_id = ?
        """,
        (verdict, fmt_amount(penalty_total, decimals), str(m_ratio), occurred_at, recorded_at, dispute_id),
    )

    if verdict != "DISMISS" and penalty_total > ZERO:
        if verdict == "MERCHANT_PENALTY":
            m_pen = penalty_total
            a_pen = ZERO
        else:
            m_pen = quantize_amount(penalty_total * m_ratio, decimals)
            a_pen = penalty_total - m_pen

        target_m = disp["merchant_id"]
        target_a = disp["agent_id"]
        disp_country = "DE"
        if disp["order_id"]:
            orow = conn.execute(
                "SELECT store_id, country, merchant_id_at_occurrence, agent_id_at_occurrence FROM orders WHERE order_id = ?",
                (disp["order_id"],),
            ).fetchone()
            if orow:
                disp_country = orow["country"]
                target_m, target_a = resolve_liability_owner(
                    conn, orow["store_id"], orow["merchant_id_at_occurrence"], orow["agent_id_at_occurrence"], occurred_at
                )
        else:
            m_node = resolve_org_snapshot(conn).get(target_m)
            if m_node:
                disp_country = m_node["country"]

        insert_ledger_entry(
            conn,
            order_id=disp["order_id"] or dispute_id,
            entry_type="DISPUTE_PENALTY",
            period=resolve_open_period(conn, disp_country, occurred_at[:7], recorded_at),
            currency=disp["currency"],
            decimals=decimals,
            merchant_id=target_m,
            agent_id=target_a,
            rider_id=None,
            merchant_delta=-m_pen,
            platform_delta=penalty_total,
            agent_delta=-a_pen,
            rider_delta=ZERO,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            explanation=f"Dispute {dispute_id} resolved ({verdict})",
        )

    return 200, {"ok": True, "dispute_id": dispute_id, "status": "RESOLVED", "verdict": verdict}


def get_dispute(conn: sqlite3.Connection, dispute_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    as_of = query.get("as_of")
    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None or (as_of is not None and not ts_le(disp["recorded_at"], as_of)):
        return 404, {"ok": False, "error": "DISPUTE_NOT_FOUND"}

    actor_id = get_actor_id()
    if not can_actor_view_entity(conn, actor_id, disp["merchant_id"], as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    decimals = get_currency_decimals(conn, disp["currency"])
    status = disp["status"]
    verdict = disp["verdict"]
    if status == "RESOLVED" and as_of is not None and disp["resolve_recorded_at"]:
        if not ts_le(disp["resolve_recorded_at"], as_of):
            status = "OPEN"
            verdict = None

    frozen_amt = disp["freeze_amount"] if status == "OPEN" else fmt_amount(ZERO, decimals)
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": disp["order_id"],
        "merchant_id": disp["merchant_id"],
        "currency": disp["currency"],
        "status": status,
        "verdict": verdict,
        "frozen_amount": frozen_amt,
        "penalty_total": disp["penalty_total"] if status == "RESOLVED" else fmt_amount(ZERO, decimals),
    }


def charge_value_added(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    service_type = str(payload.get("service_type") or "").strip()
    occurred_at = str(payload.get("occurred_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or occurred_at).strip()
    try:
        amount_ex_tax = parse_decimal(payload.get("amount_ex_tax"), "amount_ex_tax")
        tax_rate = parse_decimal(payload.get("tax_rate", "0"), "tax_rate")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_VAS_AMOUNT", "detail": str(exc)}

    if not charge_id or not merchant_id or not currency or amount_ex_tax < ZERO:
        return 400, {"ok": False, "error": "INVALID_VAS_PAYLOAD"}

    existing = conn.execute("SELECT total_charged, debt_incurred FROM value_added_charges WHERE charge_id = ?", (charge_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": existing["total_charged"],
            "debt_incurred": existing["debt_incurred"],
        }

    decimals = get_currency_decimals(conn, currency)
    amt_q = quantize_amount(amount_ex_tax, decimals)
    tax_q = quantize_amount(amt_q * tax_rate, decimals)
    total_q = amt_q + tax_q

    debt_before = _compute_entity_balances(conn, merchant_id, currency)["debt"]

    check_stage_fault("FAIL_MID_VAS")

    insert_ledger_entry(
        conn,
        order_id=charge_id,
        entry_type="VAS_CHARGE",
        period=resolve_open_period(conn, country or "DE", occurred_at[:7], recorded_at),
        currency=currency,
        decimals=decimals,
        merchant_id=merchant_id,
        agent_id=None,
        rider_id=None,
        merchant_delta=-total_q,
        platform_delta=amt_q,
        agent_delta=ZERO,
        rider_delta=ZERO,
        tax_delta=tax_q,
        customer_cash_delta=ZERO,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added service charge ({service_type})",
    )

    debt_after = _compute_entity_balances(conn, merchant_id, currency)["debt"]
    debt_incurred = max(ZERO, debt_after - debt_before)

    conn.execute(
        """
        INSERT INTO value_added_charges (
            charge_id, merchant_id, country, currency, service_type,
            amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
            occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            merchant_id,
            country,
            currency,
            service_type,
            fmt_amount(amt_q, decimals),
            str(tax_rate),
            fmt_amount(tax_q, decimals),
            fmt_amount(total_q, decimals),
            fmt_amount(debt_incurred, decimals),
            occurred_at,
            recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_amount(total_q, decimals),
        "debt_incurred": fmt_amount(debt_incurred, decimals),
    }


def clawback_debt(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    recorded_at = str(payload.get("recorded_at") or "").strip()

    if not clawback_id or not merchant_id or not currency or not recorded_at:
        return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}

    existing = conn.execute(
        "SELECT recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?",
        (clawback_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": existing["recovered_amount"],
            "remaining_debt": existing["remaining_debt"],
        }

    decimals = get_currency_decimals(conn, currency)
    debt_before = _compute_entity_balances(conn, merchant_id, currency)["debt"]

    until_dt = parse_ts(recorded_at)
    assert until_dt is not None
    pending_orders = conn.execute(
        """
        SELECT order_id, occurred_at, settlement_delay_days
        FROM orders
        WHERE merchant_id_at_occurrence = ? AND settlement_currency = ?
          AND status IN ('COMPLETED', 'CANCELLED') AND funds_stage = 'PENDING'
        ORDER BY order_id ASC
        """,
        (merchant_id, currency),
    ).fetchall()

    for po in pending_orders:
        occ_dt = parse_ts(po["occurred_at"])
        if occ_dt is None:
            continue
        delay = int(po["settlement_delay_days"] or 0)
        if occ_dt + timedelta(days=delay) <= until_dt:
            conn.execute(
                """
                UPDATE orders SET funds_stage = 'RELEASED', release_id = ?, released_at = ?, release_recorded_at = ?
                WHERE order_id = ?
                """,
                (clawback_id, recorded_at, recorded_at, po["order_id"]),
            )

    debt_after = _compute_entity_balances(conn, merchant_id, currency)["debt"]
    recovered = max(ZERO, debt_before - debt_after)

    conn.execute(
        "INSERT INTO debt_clawbacks (clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (clawback_id, merchant_id, currency, fmt_amount(recovered, decimals), fmt_amount(debt_after, decimals), recorded_at),
    )
    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_amount(recovered, decimals),
        "remaining_debt": fmt_amount(debt_after, decimals),
    }


def settle_brackets(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#25 月度超额累进阶梯清算回补。"""
    settlement_id = str(payload.get("settlement_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    settled_at = str(payload.get("settled_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or settled_at).strip()

    if not settlement_id or not country or not period or not settled_at:
        return 400, {"ok": False, "error": "INVALID_BRACKET_SETTLEMENT_PAYLOAD"}

    existing = conn.execute(
        "SELECT response_json FROM bracket_settlements WHERE settlement_id = ?",
        (settlement_id,),
    ).fetchone()
    if existing:
        return 200, json.loads(existing["response_json"])

    ord_rows = conn.execute(
        """
        SELECT order_id, store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
               settlement_currency, currency_decimals, ordered_at,
               commission_base_gmv, item_net_gmv, refunded_effective_gmv,
               commission_platform_charged, commission_agent_charged,
               splits_json, delivery_pricing_json
        FROM orders
        WHERE country = ? AND status = 'COMPLETED' AND substr(occurred_at, 1, 7) = ?
        ORDER BY occurred_at ASC
        """,
        (country, period),
    ).fetchall()

    by_merchant: dict[str, list[sqlite3.Row]] = {}
    for r in ord_rows:
        mid = r["merchant_id_at_occurrence"]
        if mid:
            by_merchant.setdefault(mid, []).append(r)

    adjustments: list[dict[str, Any]] = []
    for mid, m_orders in sorted(by_merchant.items()):
        last_ord = m_orders[-1]
        ccy = last_ord["settlement_currency"]
        decimals = int(last_ord["currency_decimals"] or 2)
        agent_id = last_ord["agent_id_at_occurrence"]

        rule = resolve_rule(conn, country=country, at=last_ord["ordered_at"])
        if rule is None:
            continue
        tiers, _ = resolve_effective_terms(conn, rule, last_ord["store_id"], mid, at=last_ord["ordered_at"])

        total_eff_gmv = ZERO
        actual_p_comm = ZERO
        actual_a_comm = ZERO
        for o in m_orders:
            base_gmv = parse_decimal(o["commission_base_gmv"] or o["item_net_gmv"] or "0", "gmv")
            ref_gmv = parse_decimal(o["refunded_effective_gmv"] or "0", "ref_gmv")
            total_eff_gmv += max(ZERO, base_gmv - ref_gmv)

            p_chg = parse_decimal(o["commission_platform_charged"] or "0", "p_chg")
            a_chg = parse_decimal(o["commission_agent_charged"] or "0", "a_chg")
            if p_chg == ZERO and a_chg == ZERO:
                sp = json.loads(o["splits_json"] or "{}")
                dp = json.loads(o["delivery_pricing_json"] or "{}")
                cust_deliv = parse_decimal(dp.get("customer_delivery_fee", "0"), "cd")
                p_chg = parse_decimal(sp.get("platform_net", "0"), "pn") - (cust_deliv - parse_decimal(sp.get("rider_net", "0"), "rn"))
                a_chg = parse_decimal(sp.get("agent_net", "0"), "an")

            ref_rows = conn.execute(
                "SELECT commission_p_reversed, commission_a_reversed FROM order_refunds WHERE order_id = ?",
                (o["order_id"],),
            ).fetchall()
            p_rev = sum((parse_decimal(rr["commission_p_reversed"] or "0", "pr") for rr in ref_rows), ZERO)
            a_rev = sum((parse_decimal(rr["commission_a_reversed"] or "0", "ar") for rr in ref_rows), ZERO)
            actual_p_comm += p_chg - p_rev
            actual_a_comm += a_chg - a_rev

        # 加上该月已有的 ADJUSTMENT 差额
        prev_adj_rows = conn.execute(
            "SELECT platform_delta, agent_delta FROM ledger_entries WHERE merchant_id = ? AND period = ? AND entry_type = 'ADJUSTMENT'",
            (mid, period),
        ).fetchall()
        for par in prev_adj_rows:
            actual_p_comm += parse_decimal(par["platform_delta"], "pd")
            actual_a_comm += parse_decimal(par["agent_delta"], "ad")

        expected_p, expected_a = calc_total_progressive_commission(tiers, total_eff_gmv, decimals)
        delta_p = expected_p - actual_p_comm
        delta_a = expected_a - actual_a_comm
        delta_m = -(delta_p + delta_a)

        if delta_p != ZERO or delta_a != ZERO:
            insert_ledger_entry(
                conn,
                order_id=f"{settlement_id}_{mid}",
                entry_type="ADJUSTMENT",
                period=resolve_open_period(conn, country, period, recorded_at),
                currency=ccy,
                decimals=decimals,
                merchant_id=mid,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=delta_m,
                platform_delta=delta_p,
                agent_delta=delta_a,
                rider_delta=ZERO,
                tax_delta=ZERO,
                customer_cash_delta=ZERO,
                occurred_at=settled_at,
                recorded_at=recorded_at,
                explanation=f"Monthly progressive bracket settlement ({period})",
            )
            adjustments.append({
                "merchant_id": mid,
                "currency": ccy,
                "delta_merchant_net": fmt_amount(delta_m, decimals),
                "delta_platform_net": fmt_amount(delta_p, decimals),
                "delta_agent_net": fmt_amount(delta_a, decimals),
            })

    resp = {
        "ok": True,
        "settlement_id": settlement_id,
        "period": period,
        "adjusted_merchants_count": len(adjustments),
        "adjustments": adjustments,
    }
    conn.execute(
        "INSERT INTO bracket_settlements (settlement_id, country, period, settled_at, recorded_at, response_json) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (settlement_id, country, period, settled_at, recorded_at, json.dumps(resp, ensure_ascii=False)),
    )
    return 200, resp
