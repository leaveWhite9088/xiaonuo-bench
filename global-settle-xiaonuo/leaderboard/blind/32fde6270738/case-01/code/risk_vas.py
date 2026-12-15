# -*- coding: utf-8 -*-
"""风控争议冻结与仲裁闭环（#20–#22）、增值服务费扣收（#23）及穿仓欠款主动追偿（#24）。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any

from accounts import (
    append_ledger_entry,
    apply_settled_delta,
    get_account_snapshot_now,
    record_pool_movement,
    release_escrow_to_settled,
    sweep_available_settled_to_debt,
)
from auth_org import assert_org_access, build_org_snapshot
from db import check_any_stage_fault
from errors import ApiError
from rules import get_currency_decimals
from transfers import resolve_order_liability_owner
from utils import (
    fmt_amount,
    iso_epoch_ms,
    normalize_iso,
    parse_non_neg_decimal,
    period_from_iso,
    quantize_amount,
)

VALID_DISPUTE_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def _resolve_merchant_lineage(
    conn: sqlite3.Connection,
    merchant_id: str,
    at_ms: int | None = None,
) -> tuple[str, str | None]:
    """返回商家的 (country, agent_id)。"""
    nodes = build_org_snapshot(conn, at_ms=at_ms, as_of_ms=None)
    if merchant_id not in nodes:
        nodes = build_org_snapshot(conn, at_ms=None, as_of_ms=None)
    if merchant_id not in nodes or nodes[merchant_id]["node_type"] != "MERCHANT":
        raise ApiError(404, "MERCHANT_NOT_FOUND", f"商家不存在: {merchant_id}")
    m_node = nodes[merchant_id]
    return m_node["country"], m_node.get("parent_id")


def open_dispute_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    order_id_raw = payload.get("order_id")
    order_id = str(order_id_raw).strip() if order_id_raw and str(order_id_raw).strip() else None
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    reason = str(payload.get("reason") or "")

    if not dispute_id or not merchant_id or not currency:
        raise ApiError(400, "INVALID_PAYLOAD", "dispute_id、merchant_id、currency 不能为空")

    existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing is not None:
        dec = int(existing["currency_decimals"])
        return {
            "ok": True,
            "dispute_id": dispute_id,
            "status": existing["status"],
            "frozen_amount": fmt_amount(existing["frozen_amount"], dec),
            "duplicate": True,
        }

    decimals = get_currency_decimals(conn, currency)
    freeze_amt = quantize_amount(parse_non_neg_decimal(payload.get("freeze_amount"), "freeze_amount"), decimals)

    open_raw = payload.get("opened_at")
    rec_raw = payload.get("recorded_at") or open_raw
    open_iso = normalize_iso(open_raw, "opened_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    open_ms = iso_epoch_ms(open_iso, "opened_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    _resolve_merchant_lineage(conn, merchant_id, at_ms=open_ms)
    target_merch_id = merchant_id
    if order_id is not None:
        ord_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if ord_row is None:
            raise ApiError(404, "ORDER_NOT_FOUND", f"争议关联订单不存在: {order_id}")
        liab_m, _ = resolve_order_liability_owner(conn, ord_row, at_ms=open_ms)
        if liab_m != ord_row["merchant_id_occ"]:
            target_merch_id = liab_m

    record_pool_movement(
        conn,
        entity_id=target_merch_id,
        currency=currency,
        frozen_delta=freeze_amt,
        occurred_at=open_iso,
        recorded_at=rec_iso,
        reason="DISPUTE_FREEZE",
        ref_id=dispute_id,
    )

    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, frozen_merchant_id, currency, currency_decimals,
            initial_freeze_amount, frozen_amount, status, verdict, penalty_total,
            merchant_penalty_ratio, reason, opened_at, opened_ms, open_recorded_at, open_recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', NULL, '0', NULL, ?, ?, ?, ?, ?)
        """,
        (
            dispute_id,
            order_id,
            target_merch_id,
            target_merch_id,
            currency,
            decimals,
            str(freeze_amt),
            str(freeze_amt),
            reason,
            open_iso,
            open_ms,
            rec_iso,
            rec_ms,
        ),
    )
    check_any_stage_fault("DISPUTE_OPEN")
    return {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_amount(freeze_amt, decimals),
    }


def resolve_dispute_api(
    conn: sqlite3.Connection,
    dispute_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    event_id = str(payload.get("event_id") or "").strip()
    verdict = str(payload.get("verdict") or "").strip().upper()
    if not event_id:
        raise ApiError(400, "INVALID_PAYLOAD", "event_id 不能为空")
    if verdict not in VALID_DISPUTE_VERDICTS:
        raise ApiError(400, "INVALID_VERDICT", f"非法仲裁结论: {verdict}")

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        raise ApiError(404, "DISPUTE_NOT_FOUND", f"争议案件不存在: {dispute_id}")

    if disp["status"] == "RESOLVED":
        if disp["resolve_event_id"] == event_id:
            return {
                "ok": True,
                "dispute_id": dispute_id,
                "status": "RESOLVED",
                "verdict": disp["verdict"],
                "duplicate": True,
            }
        raise ApiError(409, "DISPUTE_ALREADY_RESOLVED", f"争议已结案: {dispute_id}")

    occ_raw = payload.get("occurred_at")
    rec_raw = payload.get("recorded_at") or occ_raw
    occ_iso = normalize_iso(occ_raw, "occurred_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    occ_ms = iso_epoch_ms(occ_iso, "occurred_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(occ_iso)

    decimals = int(disp["currency_decimals"])
    ccy = disp["currency"]
    merchant_id = disp["merchant_id"]
    frozen_merch_id = disp["frozen_merchant_id"] or merchant_id
    order_id = disp["order_id"]
    frozen_amt = Decimal(disp["frozen_amount"])

    pen_total = quantize_amount(parse_non_neg_decimal(payload.get("penalty_total", "0"), "penalty_total"), decimals)
    m_ratio = parse_non_neg_decimal(payload.get("merchant_penalty_ratio", "1.00"), "merchant_penalty_ratio")
    if m_ratio > Decimal("1"):
        raise ApiError(400, "INVALID_PENALTY_RATIO", "merchant_penalty_ratio 不能超过 1")

    country, agent_id = _resolve_merchant_lineage(conn, merchant_id)
    store_id = None
    if order_id:
        orow = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if orow is not None:
            store_id = orow["store_id"]
            country = orow["country"]
            merchant_id, agent_id = resolve_order_liability_owner(conn, orow, at_ms=occ_ms)

    # 1. 先解除原立案冻结商家的挂冻金额
    if frozen_amt > Decimal("0"):
        record_pool_movement(
            conn,
            entity_id=frozen_merch_id,
            currency=ccy,
            frozen_delta=-frozen_amt,
            occurred_at=occ_iso,
            recorded_at=rec_iso,
            reason="DISPUTE_UNFREEZE",
            ref_id=dispute_id,
        )

    # 2. 按裁决结论执行扣罚并写入全科目总账
    zero = quantize_amount(Decimal("0"), decimals)
    if verdict == "DISMISS":
        pen_total = zero
        m_delta = p_delta = a_delta = zero
        entry_type = "DISPUTE_DISMISS"
    elif verdict == "MERCHANT_PENALTY":
        m_delta = -pen_total
        p_delta = pen_total
        a_delta = zero
        entry_type = "DISPUTE_PENALTY"
    else:
        m_pen = quantize_amount(pen_total * m_ratio, decimals)
        a_pen = pen_total - m_pen
        m_delta = -m_pen
        a_delta = -a_pen
        p_delta = pen_total
        entry_type = "DISPUTE_PENALTY"

    if m_delta != Decimal("0"):
        apply_settled_delta(
            conn,
            entity_id=merchant_id,
            currency=ccy,
            delta=m_delta,
            occurred_at=occ_iso,
            recorded_at=rec_iso,
            reason=entry_type,
            ref_id=dispute_id,
        )
    if a_delta != Decimal("0") and agent_id:
        apply_settled_delta(
            conn,
            entity_id=agent_id,
            currency=ccy,
            delta=a_delta,
            occurred_at=occ_iso,
            recorded_at=rec_iso,
            reason=entry_type,
            ref_id=dispute_id,
        )
    if p_delta != Decimal("0"):
        apply_settled_delta(
            conn,
            entity_id="PLATFORM",
            currency=ccy,
            delta=p_delta,
            occurred_at=occ_iso,
            recorded_at=rec_iso,
            reason=entry_type,
            ref_id=dispute_id,
        )

    append_ledger_entry(
        conn,
        order_id=order_id,
        entry_type=entry_type,
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        country=country,
        store_id=store_id,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=None,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=zero,
        tax_delta=zero,
        customer_cash_delta=zero,
        occurred_at=occ_raw if isinstance(occ_raw, str) else occ_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation=f"Dispute {dispute_id} resolved ({verdict})",
        ref_id=event_id,
    )

    conn.execute(
        """
        UPDATE disputes
        SET merchant_id = ?,
            frozen_amount = '0',
            status = 'RESOLVED',
            verdict = ?,
            penalty_total = ?,
            merchant_penalty_ratio = ?,
            resolve_event_id = ?,
            resolved_at = ?,
            resolved_recorded_at = ?,
            resolved_recorded_ms = ?
        WHERE dispute_id = ?
        """,
        (
            merchant_id,
            verdict,
            str(pen_total),
            str(m_ratio),
            event_id,
            occ_iso,
            rec_iso,
            rec_ms,
            dispute_id,
        ),
    )
    check_any_stage_fault("DISPUTE_RESOLVE")
    return {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "RESOLVED",
        "verdict": verdict,
    }


def get_dispute_api(
    conn: sqlite3.Connection,
    dispute_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        raise ApiError(404, "DISPUTE_NOT_FOUND", f"争议不存在: {dispute_id}")
    if as_of_ms is not None and int(disp["open_recorded_ms"]) > as_of_ms:
        raise ApiError(404, "DISPUTE_NOT_FOUND_AS_OF", f"在 as_of={as_of_raw} 时刻争议尚未立案")

    nodes = build_org_snapshot(conn, at_ms=as_of_ms, as_of_ms=as_of_ms)
    assert_org_access(actor_id, disp["merchant_id"], nodes)

    decimals = int(disp["currency_decimals"])
    if as_of_ms is not None and (disp["resolved_recorded_ms"] is None or int(disp["resolved_recorded_ms"]) > as_of_ms):
        status_v = "OPEN"
        verdict_v = None
        frozen_v = fmt_amount(disp["initial_freeze_amount"], decimals)
        pen_v = fmt_amount(Decimal("0"), decimals)
    else:
        status_v = disp["status"]
        verdict_v = disp["verdict"]
        frozen_v = fmt_amount(disp["frozen_amount"], decimals)
        pen_v = fmt_amount(disp["penalty_total"], decimals)

    return {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": disp["order_id"],
        "merchant_id": disp["merchant_id"],
        "currency": disp["currency"],
        "status": status_v,
        "verdict": verdict_v,
        "frozen_amount": frozen_v,
        "penalty_total": pen_v,
    }


def charge_vas_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    service_type = str(payload.get("service_type") or "VAS").strip().upper()

    if not charge_id or not merchant_id or not country or not currency:
        raise ApiError(400, "INVALID_PAYLOAD", "charge_id、merchant_id、country、currency 不能为空")

    dup = conn.execute("SELECT * FROM vas_charges WHERE charge_id = ?", (charge_id,)).fetchone()
    if dup is not None:
        dec = int(dup["currency_decimals"])
        return {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_amount(dup["total_charged"], dec),
            "debt_incurred": fmt_amount(dup["debt_incurred"], dec),
            "duplicate": True,
        }

    decimals = get_currency_decimals(conn, currency)
    ex_tax = quantize_amount(parse_non_neg_decimal(payload.get("amount_ex_tax"), "amount_ex_tax"), decimals)
    tax_rate = parse_non_neg_decimal(payload.get("tax_rate", "0"), "tax_rate")
    tax_amt = quantize_amount(ex_tax * tax_rate, decimals)
    total_charged = ex_tax + tax_amt

    occ_raw = payload.get("occurred_at")
    rec_raw = payload.get("recorded_at") or occ_raw
    occ_iso = normalize_iso(occ_raw, "occurred_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(occ_iso)

    _, agent_id = _resolve_merchant_lineage(conn, merchant_id)

    debt_incurred = apply_settled_delta(
        conn,
        entity_id=merchant_id,
        currency=currency,
        delta=-total_charged,
        occurred_at=occ_iso,
        recorded_at=rec_iso,
        reason=f"VAS_{service_type}",
        ref_id=charge_id,
    )
    apply_settled_delta(
        conn,
        entity_id="PLATFORM",
        currency=currency,
        delta=ex_tax,
        occurred_at=occ_iso,
        recorded_at=rec_iso,
        reason=f"VAS_{service_type}",
        ref_id=charge_id,
    )

    zero = quantize_amount(Decimal("0"), decimals)
    le_out = append_ledger_entry(
        conn,
        order_id=None,
        entry_type="VAS_CHARGE",
        period=period,
        currency=currency,
        currency_decimals=decimals,
        country=country,
        store_id=None,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=None,
        merchant_delta=-total_charged,
        platform_delta=ex_tax,
        agent_delta=zero,
        rider_delta=zero,
        tax_delta=tax_amt,
        customer_cash_delta=zero,
        occurred_at=occ_raw if isinstance(occ_raw, str) else occ_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation=f"Value-added service charge ({service_type})",
        ref_id=charge_id,
    )

    conn.execute(
        """
        INSERT INTO vas_charges (
            charge_id, merchant_id, country, currency, currency_decimals, service_type,
            amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
            period, occurred_at, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            merchant_id,
            country,
            currency,
            decimals,
            service_type,
            str(ex_tax),
            str(tax_rate),
            str(tax_amt),
            str(total_charged),
            str(debt_incurred),
            le_out["period"],
            occ_iso,
            rec_iso,
            rec_ms,
        ),
    )
    check_any_stage_fault("VAS_CHARGE")
    return {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_amount(total_charged, decimals),
        "debt_incurred": fmt_amount(debt_incurred, decimals),
    }


def clawback_debt_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    rec_raw = payload.get("recorded_at")

    if not clawback_id or not merchant_id or not currency or not rec_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "clawback_id、merchant_id、currency、recorded_at 不能为空")

    dup = conn.execute("SELECT * FROM debt_clawbacks WHERE clawback_id = ?", (clawback_id,)).fetchone()
    if dup is not None:
        return {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": dup["merchant_id"],
            "recovered_amount": dup["recovered_amount"],
            "remaining_debt": dup["remaining_debt"],
            "duplicate": True,
        }

    _resolve_merchant_lineage(conn, merchant_id)
    decimals = get_currency_decimals(conn, currency)
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    snap_before = get_account_snapshot_now(conn, merchant_id, currency)
    debt_before = snap_before["debt_balance"]

    # 1. 将该商家名下（含承债收购过户承接）已满担保期（maturity_ms <= rec_ms）的在途订单提前释放结转并优先冲抵欠款
    due_orders = conn.execute(
        """
        SELECT order_id, settlement_currency, merchant_id_occ, escrow_holder_merchant_id, agent_id_occ, rider_id,
               escrow_merchant, escrow_agent, escrow_rider
        FROM orders
        WHERE COALESCE(escrow_holder_merchant_id, merchant_id_occ) = ?
          AND settlement_currency = ?
          AND funds_stage = 'PENDING'
          AND maturity_ms IS NOT NULL
          AND maturity_ms <= ?
        ORDER BY maturity_ms ASC, order_id ASC
        """,
        (merchant_id, currency, rec_ms),
    ).fetchall()

    for r in due_orders:
        m_holder = r["escrow_holder_merchant_id"] or r["merchant_id_occ"]
        release_escrow_to_settled(
            conn,
            entity_id=m_holder,
            currency=currency,
            escrow_amount=Decimal(r["escrow_merchant"]),
            occurred_at=rec_iso,
            recorded_at=rec_iso,
            ref_id=clawback_id,
        )
        release_escrow_to_settled(
            conn,
            entity_id=r["agent_id_occ"],
            currency=currency,
            escrow_amount=Decimal(r["escrow_agent"]),
            occurred_at=rec_iso,
            recorded_at=rec_iso,
            ref_id=clawback_id,
        )
        release_escrow_to_settled(
            conn,
            entity_id=r["rider_id"],
            currency=currency,
            escrow_amount=Decimal(r["escrow_rider"]),
            occurred_at=rec_iso,
            recorded_at=rec_iso,
            ref_id=clawback_id,
        )
        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED',
                escrow_merchant = '0',
                escrow_agent = '0',
                escrow_rider = '0',
                release_id = ?,
                released_at = ?,
                release_recorded_at = ?,
                release_recorded_ms = ?
            WHERE order_id = ?
            """,
            (clawback_id, rec_iso, rec_iso, rec_ms, r["order_id"]),
        )

    # 2. 同时用账上未冻结的可用已结算资金冲抵存量欠款
    sweep_available_settled_to_debt(
        conn,
        entity_id=merchant_id,
        currency=currency,
        occurred_at=rec_iso,
        recorded_at=rec_iso,
        ref_id=clawback_id,
    )

    snap_after = get_account_snapshot_now(conn, merchant_id, currency)
    debt_after = snap_after["debt_balance"]
    recovered = max(Decimal("0"), debt_before - debt_after)

    rec_str = fmt_amount(recovered, decimals)
    rem_str = fmt_amount(debt_after, decimals)

    conn.execute(
        """
        INSERT INTO debt_clawbacks (clawback_id, merchant_id, currency, recorded_at, recovered_amount, remaining_debt)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (clawback_id, merchant_id, currency, rec_iso, rec_str, rem_str),
    )
    check_any_stage_fault("DEBT_CLAWBACK")
    return {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": rec_str,
        "remaining_debt": rem_str,
    }
