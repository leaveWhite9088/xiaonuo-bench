# -*- coding: utf-8 -*-
"""投诉争议冻结与仲裁结案入总账、增值服务费扣收及穿仓欠款主动追偿（debt/clawback）引擎。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import (
    _load_account_row,
    apply_settled_credit_repaying_debt,
    apply_settled_deduction_with_debt,
    record_pool_deltas,
)
from core.fx_transfer import resolve_post_event_liability_owners
from core.org_rider import can_actor_view_org, get_hq_id, resolve_org_snapshot
from core.periods import resolve_posting_period
from core.rules import get_currency_decimals
from core.utils import BizError, fmt_money, parse_iso_ts, quantize_money, to_dec, ts_to_period
from db import TrackedConnection

VALID_VERDICTS = {"DISMISS", "MERCHANT_PENALTY", "SPLIT_LIABILITY"}


def open_dispute(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    dispute_id = str(payload.get("dispute_id") or "").strip()
    raw_order_id = payload.get("order_id")
    order_id = str(raw_order_id).strip() if raw_order_id is not None and str(raw_order_id).strip() else None
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    reason = str(payload.get("reason") or "")
    opened_at = str(payload.get("opened_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or opened_at).strip()

    if not dispute_id or not merchant_id or not currency or not opened_at:
        raise BizError(400, "INVALID_DISPUTE", "dispute_id, merchant_id, currency, opened_at 不能为空")

    decimals = get_currency_decimals(conn, currency)
    freeze_amt = quantize_money(
        to_dec(payload.get("freeze_amount"), "freeze_amount", allow_neg=False, allow_zero=False),
        decimals,
    )
    open_ts = parse_iso_ts(opened_at, "opened_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "status": existing["status"],
            "frozen_amount": existing["frozen_amount"],
        }

    m_row = conn.execute(
        "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
        (merchant_id,),
    ).fetchone()
    if m_row is None or m_row["node_type"] != "MERCHANT":
        raise BizError(404, "MERCHANT_NOT_FOUND", f"商家不存在: {merchant_id}")

    if order_id is not None:
        o_row = conn.execute("SELECT order_id FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if o_row is None:
            raise BizError(404, "ORDER_NOT_FOUND", f"涉案订单不存在: {order_id}")

    # 支持风控超额挂冻（frozen_balance 增加，available_balance 锁死为 0 直至后续入账填满或结案解冻）
    record_pool_deltas(
        conn,
        entity_id=merchant_id,
        currency=currency,
        decimals=decimals,
        ref_type="DISPUTE_OPEN",
        ref_id=dispute_id,
        recorded_at=recorded_at,
        recorded_at_ts=rec_ts,
        d_frozen=freeze_amt,
    )

    conn.execute(
        """
        INSERT INTO disputes (
            dispute_id, order_id, merchant_id, currency, decimals, status, verdict,
            initial_freeze_amount, frozen_amount, penalty_total, merchant_penalty_ratio,
            reason, opened_at, opened_at_ts, opened_recorded_at, opened_recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, 'OPEN', NULL, ?, ?, ?, NULL, ?, ?, ?, ?, ?)
        """,
        (
            dispute_id,
            order_id,
            merchant_id,
            currency,
            decimals,
            fmt_money(freeze_amt, decimals),
            fmt_money(freeze_amt, decimals),
            fmt_money(Decimal("0"), decimals),
            reason,
            opened_at,
            open_ts,
            recorded_at,
            rec_ts,
        ),
    )

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "OPEN",
        "frozen_amount": fmt_money(freeze_amt, decimals),
    }


def resolve_dispute(
    conn: TrackedConnection,
    dispute_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    event_id = str(payload.get("event_id") or "").strip()
    verdict = str(payload.get("verdict") or "").strip().upper()
    occurred_at = str(payload.get("occurred_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or occurred_at).strip()

    if not event_id or not dispute_id or not occurred_at:
        raise BizError(400, "INVALID_DISPUTE_RESOLVE", "缺少 event_id, dispute_id 或 occurred_at")
    if verdict not in VALID_VERDICTS:
        raise BizError(400, "INVALID_VERDICT", f"非法仲裁结论: {verdict}")

    occ_ts = parse_iso_ts(occurred_at, "occurred_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        raise BizError(404, "DISPUTE_NOT_FOUND", f"争议单不存在: {dispute_id}")

    if disp["status"] == "RESOLVED":
        if disp["resolve_event_id"] == event_id or disp["verdict"] == verdict:
            return 200, {
                "ok": True,
                "dispute_id": dispute_id,
                "status": "RESOLVED",
                "verdict": disp["verdict"],
            }
        raise BizError(409, "DISPUTE_ALREADY_RESOLVED", "争议单已结案且结论冲突")

    decimals = int(disp["decimals"])
    ccy = str(disp["currency"])
    merch_id = str(disp["merchant_id"])
    frozen_amt = Decimal(disp["frozen_amount"])

    pen_total = quantize_money(
        to_dec(payload.get("penalty_total", "0"), "penalty_total", allow_neg=False, allow_zero=True),
        decimals,
    )
    m_ratio = to_dec(payload.get("merchant_penalty_ratio", "1.00"), "merchant_penalty_ratio")
    if m_ratio > Decimal("1"):
        raise BizError(400, "INVALID_PENALTY_RATIO", "merchant_penalty_ratio 不能超过 1")

    orgs = resolve_org_snapshot(conn, valid_at_ts=occ_ts, as_of_ts=rec_ts)
    if merch_id not in orgs:
        orgs = resolve_org_snapshot(conn)
    agent_id = str(orgs[merch_id]["parent_id"]) if merch_id in orgs and orgs[merch_id]["parent_id"] else ""
    hq_id = get_hq_id(orgs)

    # 1) 先全额解除该争议单冻结
    if frozen_amt > Decimal("0"):
        record_pool_deltas(
            conn,
            entity_id=merch_id,
            currency=ccy,
            decimals=decimals,
            ref_type="DISPUTE_UNFREEZE",
            ref_id=dispute_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
            d_frozen=-frozen_amt,
        )

    # 2) 按裁决计算各方罚没金额并全部写入总账分录（五方变动和严格为 0）
    zero_q = quantize_money(Decimal("0"), decimals)
    if verdict == "DISMISS":
        pen_total = zero_q
        merch_delta = zero_q
        agent_delta = zero_q
        plat_delta = zero_q
        entry_type = "DISPUTE_DISMISS"
    elif verdict == "MERCHANT_PENALTY":
        merch_delta = -pen_total
        agent_delta = zero_q
        plat_delta = pen_total
        entry_type = "DISPUTE_PENALTY"
    else:
        # SPLIT_LIABILITY
        m_pen = quantize_money(pen_total * m_ratio, decimals)
        a_pen = quantize_money(pen_total - m_pen, decimals)
        merch_delta = -m_pen
        agent_delta = -a_pen
        plat_delta = pen_total
        entry_type = "DISPUTE_PENALTY"

    store_id = None
    liab_merch_id = merch_id
    liab_agent_id = agent_id
    disp_country = str(orgs[merch_id]["country"]) if merch_id in orgs else "GLOBAL"

    if disp["order_id"]:
        o_row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (disp["order_id"],)).fetchone()
        if o_row is not None:
            store_id = o_row["store_id"]
            disp_country = str(o_row["country"])
            if o_row["merchant_id_occ"]:
                liab_merch_id, liab_agent_id = resolve_post_event_liability_owners(
                    conn, o_row, occ_ts, rec_ts
                )

    period = resolve_posting_period(conn, disp_country, ts_to_period(occurred_at), recorded_at)
    ref_order_id = str(disp["order_id"] or dispute_id)

    cur = conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
        ) VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
        """,
        (
            ref_order_id,
            entry_type,
            disp_country,
            period,
            ccy,
            decimals,
            store_id,
            liab_merch_id,
            liab_agent_id,
            fmt_money(merch_delta, decimals),
            fmt_money(plat_delta, decimals),
            fmt_money(agent_delta, decimals),
            fmt_money(zero_q, decimals),
            fmt_money(zero_q, decimals),
            fmt_money(zero_q, decimals),
            occurred_at,
            occ_ts,
            recorded_at,
            rec_ts,
            f"Dispute {dispute_id} resolved ({verdict})",
        ),
    )
    seq = int(cur.lastrowid)
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

    # 3) 执行罚没扣款（在 ASSUME_LIABILITIES 过户后由受让新商家及新代理承担）与平台风控入账
    if merch_delta < Decimal("0"):
        apply_settled_deduction_with_debt(
            conn,
            entity_id=liab_merch_id,
            currency=ccy,
            decimals=decimals,
            deduction_abs=abs(merch_delta),
            ref_type="DISPUTE_PENALTY",
            ref_id=dispute_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )
    if agent_delta < Decimal("0") and liab_agent_id:
        apply_settled_deduction_with_debt(
            conn,
            entity_id=liab_agent_id,
            currency=ccy,
            decimals=decimals,
            deduction_abs=abs(agent_delta),
            ref_type="DISPUTE_PENALTY",
            ref_id=dispute_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )
    if plat_delta > Decimal("0"):
        apply_settled_credit_repaying_debt(
            conn,
            entity_id=hq_id,
            currency=ccy,
            decimals=decimals,
            credit_amount=plat_delta,
            ref_type="DISPUTE_PENALTY",
            ref_id=dispute_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
            from_pending=False,
        )

    # 若关联具体订单，同步更新订单净分账快照以便 explain 一致反映仲裁影响
    if disp["order_id"] and (merch_delta != Decimal("0") or plat_delta != Decimal("0") or agent_delta != Decimal("0")):
        ord_row = conn.execute("SELECT net_splits_json, currency_decimals FROM orders WHERE order_id = ?", (disp["order_id"],)).fetchone()
        if ord_row is not None and ord_row["net_splits_json"] and ord_row["net_splits_json"] != "{}":
            od = int(ord_row["currency_decimals"] or decimals)
            osp = json.loads(ord_row["net_splits_json"])
            nsp = {
                "customer_paid": osp["customer_paid"],
                "merchant_net": fmt_money(Decimal(osp["merchant_net"]) + merch_delta, od),
                "platform_net": fmt_money(Decimal(osp["platform_net"]) + plat_delta, od),
                "agent_net": fmt_money(Decimal(osp["agent_net"]) + agent_delta, od),
                "rider_net": osp["rider_net"],
                "tax_amount": osp["tax_amount"],
            }
            conn.execute("UPDATE orders SET net_splits_json = ? WHERE order_id = ?", (json.dumps(nsp, ensure_ascii=False), disp["order_id"]))

    conn.execute(
        """
        UPDATE disputes SET
            status = 'RESOLVED',
            verdict = ?,
            frozen_amount = ?,
            penalty_total = ?,
            merchant_penalty_ratio = ?,
            resolve_event_id = ?,
            resolved_at = ?,
            resolved_at_ts = ?,
            resolved_recorded_at = ?,
            resolved_recorded_at_ts = ?
        WHERE dispute_id = ?
        """,
        (
            verdict,
            fmt_money(zero_q, decimals),
            fmt_money(pen_total, decimals),
            str(m_ratio),
            event_id,
            occurred_at,
            occ_ts,
            recorded_at,
            rec_ts,
            dispute_id,
        ),
    )

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": "RESOLVED",
        "verdict": verdict,
    }


def get_dispute(
    conn: TrackedConnection,
    actor_id: str,
    dispute_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    disp = conn.execute("SELECT * FROM disputes WHERE dispute_id = ?", (dispute_id,)).fetchone()
    if disp is None:
        raise BizError(404, "DISPUTE_NOT_FOUND", f"争议单不存在: {dispute_id}")
    if as_of_ts is not None and int(disp["opened_recorded_at_ts"]) > as_of_ts:
        raise BizError(404, "DISPUTE_NOT_FOUND", f"在 as_of={as_of_raw} 时争议单尚未立案")

    merch_id = str(disp["merchant_id"])
    orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
    if merch_id not in orgs:
        orgs = resolve_org_snapshot(conn)
    if not (
        not actor_id
        or actor_id == "HQ"
        or (actor_id in orgs and orgs[actor_id]["node_type"] == "HQ")
        or can_actor_view_org(orgs, actor_id, merch_id)
    ):
        raise BizError(403, "FORBIDDEN", "无权查看该争议详情")

    decimals = int(disp["decimals"])
    is_resolved = (
        disp["status"] == "RESOLVED"
        and (as_of_ts is None or (disp["resolved_recorded_at_ts"] is not None and int(disp["resolved_recorded_at_ts"]) <= as_of_ts))
    )

    if is_resolved:
        return 200, {
            "ok": True,
            "dispute_id": dispute_id,
            "order_id": disp["order_id"],
            "merchant_id": merch_id,
            "currency": disp["currency"],
            "status": "RESOLVED",
            "verdict": disp["verdict"],
            "frozen_amount": fmt_money(Decimal("0"), decimals),
            "penalty_total": disp["penalty_total"],
        }

    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": disp["order_id"],
        "merchant_id": merch_id,
        "currency": disp["currency"],
        "status": "OPEN",
        "verdict": None,
        "frozen_amount": disp["initial_freeze_amount"],
        "penalty_total": fmt_money(Decimal("0"), decimals),
    }


def charge_value_added(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    charge_id = str(payload.get("charge_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    currency = str(payload.get("currency") or "").strip().upper()
    service_type = str(payload.get("service_type") or "").strip().upper()
    occurred_at = str(payload.get("occurred_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or occurred_at).strip()

    if not charge_id or not merchant_id or not currency or not service_type or not occurred_at:
        raise BizError(400, "INVALID_VAS_CHARGE", "缺少必填增值服务扣费字段")

    existing = conn.execute("SELECT * FROM value_added_charges WHERE charge_id = ?", (charge_id,)).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": existing["total_charged"],
            "debt_incurred": existing["debt_incurred"],
        }

    m_row = conn.execute(
        "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
        (merchant_id,),
    ).fetchone()
    if m_row is None or m_row["node_type"] != "MERCHANT":
        raise BizError(404, "MERCHANT_NOT_FOUND", f"商家不存在: {merchant_id}")

    decimals = get_currency_decimals(conn, currency)
    amt_ex = quantize_money(
        to_dec(payload.get("amount_ex_tax"), "amount_ex_tax", allow_neg=False, allow_zero=False),
        decimals,
    )
    tax_rate = to_dec(payload.get("tax_rate", "0"), "tax_rate", allow_neg=False, allow_zero=True)
    tax_amt = quantize_money(amt_ex * tax_rate, decimals)
    total_charged = quantize_money(amt_ex + tax_amt, decimals)

    occ_ts = parse_iso_ts(occurred_at, "occurred_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")
    period = resolve_posting_period(conn, country, ts_to_period(occurred_at), recorded_at)

    orgs = resolve_org_snapshot(conn, valid_at_ts=occ_ts, as_of_ts=rec_ts)
    if merchant_id not in orgs:
        orgs = resolve_org_snapshot(conn)
    agent_id = str(orgs[merchant_id]["parent_id"]) if merchant_id in orgs and orgs[merchant_id]["parent_id"] else ""
    hq_id = get_hq_id(orgs)

    debt_before = _load_account_row(conn, merchant_id, currency)["debt_balance"]
    apply_settled_deduction_with_debt(
        conn,
        entity_id=merchant_id,
        currency=currency,
        decimals=decimals,
        deduction_abs=total_charged,
        ref_type="VALUE_ADDED_FEE",
        ref_id=charge_id,
        recorded_at=recorded_at,
        recorded_at_ts=rec_ts,
    )
    debt_after = _load_account_row(conn, merchant_id, currency)["debt_balance"]
    debt_incurred = max(Decimal("0"), quantize_money(debt_after - debt_before, decimals))

    apply_settled_credit_repaying_debt(
        conn,
        entity_id=hq_id,
        currency=currency,
        decimals=decimals,
        credit_amount=amt_ex,
        ref_type="VALUE_ADDED_FEE",
        ref_id=charge_id,
        recorded_at=recorded_at,
        recorded_at_ts=rec_ts,
        from_pending=False,
    )

    zero_q = quantize_money(Decimal("0"), decimals)
    cur = conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
        ) VALUES (NULL, ?, 'VALUE_ADDED_FEE', ?, ?, ?, ?, NULL, ?, ?, '', ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            country,
            period,
            currency,
            decimals,
            merchant_id,
            agent_id,
            fmt_money(-total_charged, decimals),
            fmt_money(amt_ex, decimals),
            fmt_money(zero_q, decimals),
            fmt_money(zero_q, decimals),
            fmt_money(tax_amt, decimals),
            fmt_money(zero_q, decimals),
            occurred_at,
            occ_ts,
            recorded_at,
            rec_ts,
            f"Value-added service charge: {service_type}",
        ),
    )
    seq = int(cur.lastrowid)
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

    conn.execute(
        """
        INSERT INTO value_added_charges (
            charge_id, merchant_id, country, currency, decimals, service_type,
            amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred,
            period, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            charge_id,
            merchant_id,
            country,
            currency,
            decimals,
            service_type,
            fmt_money(amt_ex, decimals),
            str(tax_rate),
            fmt_money(tax_amt, decimals),
            fmt_money(total_charged, decimals),
            fmt_money(debt_incurred, decimals),
            period,
            occurred_at,
            occ_ts,
            recorded_at,
            rec_ts,
        ),
    )

    return 200, {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt_money(total_charged, decimals),
        "debt_incurred": fmt_money(debt_incurred, decimals),
    }


def clawback_debt(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    recorded_at = str(payload.get("recorded_at") or "").strip()

    if not clawback_id or not merchant_id or not currency or not recorded_at:
        raise BizError(400, "INVALID_CLAWBACK", "clawback_id, merchant_id, currency, recorded_at 不能为空")

    rec_ts = parse_iso_ts(recorded_at, "recorded_at")
    existing = conn.execute("SELECT * FROM debt_clawbacks WHERE clawback_id = ?", (clawback_id,)).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": existing["merchant_id"],
            "recovered_amount": existing["recovered_amount"],
            "remaining_debt": existing["remaining_debt"],
        }

    m_row = conn.execute(
        "SELECT node_type FROM org_changes WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
        (merchant_id,),
    ).fetchone()
    if m_row is None:
        raise BizError(404, "MERCHANT_NOT_FOUND", f"实体不存在: {merchant_id}")

    decimals = get_currency_decimals(conn, currency)
    acc_before = _load_account_row(conn, merchant_id, currency)
    debt_before = acc_before["debt_balance"]

    # 1) 提前结转该商家名下已满担保期（完单时间 + settlement_delay_days <= recorded_at）的在途单
    matured_orders = conn.execute(
        """
        SELECT * FROM orders
        WHERE funds_stage = 'PENDING' AND settlement_currency = ? AND release_due_ts <= ?
        ORDER BY occurred_at_ts ASC, order_id ASC
        """,
        (currency, rec_ts),
    ).fetchall()

    for ord_row in matured_orders:
        pending_map: dict[str, str] = json.loads(ord_row["pending_entity_amounts_json"] or "{}")
        if merchant_id not in pending_map:
            continue
        oid = str(ord_row["order_id"])
        od = int(ord_row["currency_decimals"] or decimals)
        for ent_id, amt_str in pending_map.items():
            amt = Decimal(amt_str)
            if amt > Decimal("0"):
                apply_settled_credit_repaying_debt(
                    conn,
                    entity_id=ent_id,
                    currency=currency,
                    decimals=od,
                    credit_amount=amt,
                    ref_type="CLAWBACK_EARLY_RELEASE",
                    ref_id=oid,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                    from_pending=True,
                )
        conn.execute(
            """
            UPDATE orders SET
                funds_stage = 'RELEASED',
                pending_entity_amounts_json = '{}',
                released_at = ?,
                released_at_ts = ?,
                release_id = ?
            WHERE order_id = ?
            """,
            (recorded_at, rec_ts, clawback_id, oid),
        )
        conn.execute(
            """
            INSERT INTO order_state_events (
                order_id, status, funds_stage, settlement_currency, currency_decimals,
                fx_rate_used, rule_id_used, merchant_id_occ, agent_id_occ,
                tax_breakdown_json, recorded_at, recorded_at_ts
            ) VALUES (?, ?, 'RELEASED', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                oid,
                ord_row["status"],
                currency,
                od,
                ord_row["fx_rate_used"],
                ord_row["rule_id_used"],
                ord_row["merchant_id_occ"],
                ord_row["agent_id_occ"],
                ord_row["tax_breakdown_json"],
                recorded_at,
                rec_ts,
            ),
        )

    # 2) 连同账上已有可自由支配的已入账结算资金（如解冻释放后结余）一并冲抵 debt_balance
    acc_mid = _load_account_row(conn, merchant_id, currency)
    if acc_mid["debt_balance"] > Decimal("0"):
        free_settled = max(
            Decimal("0"),
            acc_mid["settled_balance"] - acc_mid["frozen_balance"],
        )
        offset = min(acc_mid["debt_balance"], free_settled)
        if offset > Decimal("0"):
            record_pool_deltas(
                conn,
                entity_id=merchant_id,
                currency=currency,
                decimals=decimals,
                ref_type="DEBT_CLAWBACK_OFFSET",
                ref_id=clawback_id,
                recorded_at=recorded_at,
                recorded_at_ts=rec_ts,
                d_settled=-offset,
                d_debt=-offset,
            )

    acc_after = _load_account_row(conn, merchant_id, currency)
    debt_after = acc_after["debt_balance"]
    recovered = max(Decimal("0"), quantize_money(debt_before - debt_after, decimals))

    conn.execute(
        """
        INSERT INTO debt_clawbacks (
            clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            clawback_id,
            merchant_id,
            currency,
            fmt_money(recovered, decimals),
            fmt_money(debt_after, decimals),
            recorded_at,
            rec_ts,
        ),
    )

    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_money(recovered, decimals),
        "remaining_debt": fmt_money(debt_after, decimals),
    }
