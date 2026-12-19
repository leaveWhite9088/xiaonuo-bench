# -*- coding: utf-8 -*-
"""Round 3 全球财资、汇率点差、双模式门店并购过户、提现与银行回单自动凑单核销、退汇重入账、会计封账与年度返点追溯引擎。"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from decimal import Decimal

from accounts import (
    apply_account_movement,
    apply_settled_delta_with_debt,
    compute_available_balance,
    ensure_account,
    get_account_balance,
    infer_currency_decimals,
    record_ledger_entry,
    resolve_open_accounting_period,
)
from campaigns import get_campaign_status
from db import check_stage_fault
from orgs import get_org_snapshot, get_rider_at, upsert_org
from rules import compute_progressive_commission, resolve_effective_rule
from utils import (
    AppError,
    fmt_dec,
    fmt_rate,
    now_iso,
    parse_iso,
    period_of,
    quantize_dec,
    to_dec,
    to_iso,
)


VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


# ==================== #29–#30 多币种官方牌价与换汇点差 ====================

def upsert_fx_rate(conn: sqlite3.Connection, payload: dict) -> dict:
    base_ccy = str(payload.get("base_currency") or "").strip().upper()
    quote_ccy = str(payload.get("quote_currency") or "").strip().upper()
    rate = to_dec(payload.get("rate"), field="rate")
    spread_raw = payload.get("spread_bps", 0)
    try:
        spread_bps = int(spread_raw)
    except (TypeError, ValueError):
        raise AppError(400, "INVALID_SPREAD_BPS", "spread_bps must be integer")

    eff_date = str(payload.get("effective_date") or "").strip()[:10]
    rec_at = to_iso(payload.get("recorded_at")) or now_iso()

    if not base_ccy or not quote_ccy or rate is None or rate <= Decimal("0") or len(eff_date) != 10:
        raise AppError(400, "INVALID_FX_UPSERT", "Invalid base_currency, quote_currency, rate, or effective_date")
    if spread_bps < 0 or spread_bps >= 10000:
        raise AppError(400, "INVALID_SPREAD_BPS", "spread_bps must be in [0, 9999]")

    conn.execute(
        """
        INSERT INTO fx_rates (base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (base_ccy, quote_ccy, fmt_rate(rate, 4), spread_bps, eff_date, rec_at),
    )
    return {
        "ok": True,
        "base_currency": base_ccy,
        "quote_currency": quote_ccy,
        "effective_date": eff_date,
    }


def lookup_fx_quote(
    conn: sqlite3.Connection,
    base_ccy: str,
    quote_ccy: str,
    date_str: str,
    as_of: str | None = None,
) -> dict:
    base = (base_ccy or "").strip().upper()
    quote = (quote_ccy or "").strip().upper()
    dt_s = (date_str or "").strip()[:10]
    if not base or not quote or not dt_s:
        raise AppError(400, "MISSING_FX_PARAMS", "base, quote, and date are required")

    if base == quote:
        return {
            "ok": True,
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": dt_s,
            "rate": "1.0000",
            "spread_bps": 0,
            "effective_rate_after_spread": "1.0000",
            "_raw_mid_rate": Decimal("1"),
            "_raw_eff_rate": Decimal("1"),
        }

    as_of_dt = parse_iso(as_of) if as_of else None
    rows = conn.execute(
        """
        SELECT * FROM fx_rates
        WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?
        ORDER BY seq ASC
        """,
        (base, quote, dt_s),
    ).fetchall()

    valid = []
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        valid.append(r)

    if not valid:
        raise AppError(404, "FX_RATE_NOT_FOUND", f"No FX rate for {base}->{quote} on or before {dt_s}")

    best = max(
        valid,
        key=lambda r: (r["effective_date"], parse_iso(r["recorded_at"]) or datetime.min, r["seq"]),
    )
    mid_rate = Decimal(best["rate"])
    spread_bps = int(best["spread_bps"])
    eff_after = mid_rate * (Decimal("1") - (Decimal(spread_bps) / Decimal("10000")))

    return {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": best["effective_date"],
        "rate": fmt_rate(mid_rate, 4),
        "spread_bps": spread_bps,
        "effective_rate_after_spread": fmt_rate(eff_after, 4),
        "_raw_mid_rate": mid_rate,
        "_raw_eff_rate": eff_after,
    }


def get_fx_quote_view(conn: sqlite3.Connection, query: dict[str, str]) -> dict:
    base = query.get("base") or query.get("base_currency") or ""
    quote = query.get("quote") or query.get("quote_currency") or ""
    date_s = query.get("date") or now_iso()[:10]
    as_of = query.get("as_of")
    q = lookup_fx_quote(conn, base, quote, date_s, as_of=as_of)
    return {k: v for k, v in q.items() if not k.startswith("_")}


# ==================== #31 门店所有权双模式并购过户 ====================

def resolve_order_liability_holder(
    conn: sqlite3.Connection,
    ord_row: sqlite3.Row,
    event_at: str,
) -> tuple[str, str]:
    """
    判定针对历史老订单在 event_at 时刻发生售后退款、关联争议扣罚或年度返点重算时的责任/收益主体 (merchant_id, agent_id)：
    - 若该门店存在生效时间 <= event_at 且晚于下单时间的 ASSUME_LIABILITIES 承债并购，则由最新承债收购商家及其上级代理承担；
    - 若为 CLEAN_CUTOFF 或无承债过户，则继续归属原发生时商家 (merchant_id_at_occurrence) 及原代理！
    """
    store_id = ord_row["store_id"]
    occ_merch = ord_row["merchant_id_at_occurrence"]
    occ_agent = ord_row["agent_id_at_occurrence"]
    ord_at = ord_row["ordered_at"] or ord_row["settled_at"]

    transfers = conn.execute(
        "SELECT * FROM store_transfers WHERE store_id = ? ORDER BY effective_from ASC, seq ASC",
        (store_id,),
    ).fetchall()
    if not transfers:
        return occ_merch, occ_agent

    evt_dt = parse_iso(event_at)
    ord_dt = parse_iso(ord_at) if ord_at else None

    holder_m = occ_merch
    holder_a = occ_agent
    for tr in transfers:
        eff_dt = parse_iso(tr["effective_from"])
        if eff_dt is None:
            continue
        if evt_dt and eff_dt > evt_dt:
            continue
        if ord_dt and eff_dt <= ord_dt:
            continue
        if tr["transfer_mode"] == "ASSUME_LIABILITIES":
            holder_m = tr["new_merchant_id"]
            holder_a = tr["new_agent_id"]
    return holder_m, holder_a


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict) -> dict:
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    mode = str(payload.get("transfer_mode") or "").strip().upper()
    eff_from = to_iso(payload.get("effective_from")) or now_iso()
    rec_at = to_iso(payload.get("recorded_at")) or eff_from

    if not transfer_id or not store_id or not new_merchant_id or mode not in VALID_TRANSFER_MODES:
        raise AppError(400, "INVALID_STORE_TRANSFER", "Invalid transfer_id, new_merchant_id, or transfer_mode")

    existing = conn.execute("SELECT * FROM store_transfers WHERE transfer_id = ?", (transfer_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
        }

    nodes = get_org_snapshot(conn, at=eff_from)
    all_nodes = get_org_snapshot(conn)
    st_node = nodes.get(store_id) or all_nodes.get(store_id)
    if not st_node or st_node["node_type"] != "STORE":
        raise AppError(404, "STORE_NOT_FOUND", f"Store not found: {store_id}")

    new_m_node = nodes.get(new_merchant_id) or all_nodes.get(new_merchant_id)
    if not new_m_node or new_m_node["node_type"] != "MERCHANT":
        raise AppError(404, "MERCHANT_NOT_FOUND", f"Target merchant not found: {new_merchant_id}")

    old_merchant_id = st_node.get("parent_id") or ""
    old_m_node = nodes.get(old_merchant_id) or all_nodes.get(old_merchant_id)
    old_agent_id = (old_m_node.get("parent_id") or "") if old_m_node else ""
    new_agent_id = new_m_node.get("parent_id") or ""

    upsert_org(conn, {
        "change_id": f"TRF_ORG_{transfer_id}",
        "node_id": store_id,
        "node_type": "STORE",
        "parent_id": new_merchant_id,
        "country": st_node.get("country") or new_m_node.get("country") or "",
        "effective_from": eff_from,
        "recorded_at": rec_at,
        "metadata": st_node.get("metadata") or {},
    })

    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, mode, eff_from, rec_at,
        ),
    )

    check_stage_fault("FAIL_MID_STORE_TRANSFER")

    if mode == "ASSUME_LIABILITIES" and old_merchant_id != new_merchant_id:
        eff_dt = parse_iso(eff_from)
        pending_orders = conn.execute(
            "SELECT * FROM orders WHERE store_id = ? AND funds_stage = 'PENDING'",
            (store_id,),
        ).fetchall()
        for ord_r in pending_orders:
            ord_dt = parse_iso(ord_r["ordered_at"] or ord_r["settled_at"])
            if eff_dt and ord_dt and ord_dt >= eff_dt:
                continue

            oid = ord_r["order_id"]
            ccy = ord_r["settlement_currency"]
            decimals = int(ord_r["currency_decimals"])
            cur_ben_m = ord_r["beneficiary_merchant_id"] or ord_r["merchant_id_at_occurrence"]

            if cur_ben_m == new_merchant_id:
                continue

            le_rows = conn.execute(
                "SELECT merchant_id, merchant_delta FROM ledger_entries WHERE order_id = ? AND funds_pool = 'PENDING'",
                (oid,),
            ).fetchall()
            # 统计原受益商家在该单 PENDING 池上的实际待结算净额
            if le_rows:
                m_pending_amt = sum(
                    (Decimal(r["merchant_delta"]) for r in le_rows if r["merchant_id"] == cur_ben_m),
                    Decimal("0"),
                )
            else:
                sp = json.loads(ord_r["splits_json"] or "{}")
                m_pending_amt = Decimal(sp.get("merchant_net", "0"))

            if m_pending_amt != Decimal("0"):
                apply_account_movement(
                    conn,
                    entity_id=cur_ben_m,
                    currency=ccy,
                    decimals=decimals,
                    pending_delta=-m_pending_amt,
                    ref_type="TRANSFER_PENDING_OUT",
                    ref_id=transfer_id,
                    order_id=oid,
                    occurred_at=eff_from,
                    recorded_at=rec_at,
                )
                apply_account_movement(
                    conn,
                    entity_id=new_merchant_id,
                    currency=ccy,
                    decimals=decimals,
                    pending_delta=m_pending_amt,
                    ref_type="TRANSFER_PENDING_IN",
                    ref_id=transfer_id,
                    order_id=oid,
                    occurred_at=eff_from,
                    recorded_at=rec_at,
                )

            conn.execute(
                "UPDATE orders SET beneficiary_merchant_id = ?, beneficiary_agent_id = ? WHERE order_id = ?",
                (new_merchant_id, new_agent_id, oid),
            )

    return {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": mode,
    }


# ==================== #32–#34 提现风控拦截、银行水单凑单对账与退汇冲正 ====================

def _find_exact_subset_withdrawals(
    candidates: list[sqlite3.Row],
    target_payout: Decimal,
) -> list[sqlite3.Row] | None:
    items = [(r, Decimal(r["payout_amount"])) for r in candidates]
    n = len(items)
    if n == 0:
        return None

    for r, amt in items:
        if amt == target_payout:
            return [r]

    suffix_sum = [Decimal("0")] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sum[i] = suffix_sum[i + 1] + items[i][1]

    chosen: list[sqlite3.Row] = []

    def _dfs(idx: int, rem: Decimal) -> bool:
        if rem == Decimal("0"):
            return len(chosen) > 0
        if idx >= n or rem < Decimal("0") or suffix_sum[idx] < rem:
            return False
        r, amt = items[idx]
        if amt <= rem:
            chosen.append(r)
            if _dfs(idx + 1, rem - amt):
                return True
            chosen.pop()
        return _dfs(idx + 1, rem)

    if _dfs(0, target_payout):
        return chosen
    return None


def _reconcile_matched_withdrawals(
    conn: sqlite3.Connection,
    bank_txn_id: str,
    wd_rows: list[sqlite3.Row],
    paid_at: str,
    recorded_at: str,
) -> list[str]:
    matched_ids: list[str] = []
    for wd in wd_rows:
        wid = wd["withdrawal_id"]
        ent_id = wd["entity_id"]
        ccy = wd["currency"]
        dec = int(wd["currency_decimals"])
        amt = Decimal(wd["amount"])

        apply_account_movement(
            conn,
            entity_id=ent_id,
            currency=ccy,
            decimals=dec,
            pending_withdrawal_delta=-amt,
            withdrawn_delta=amt,
            ref_type="BANK_RECONCILED",
            ref_id=bank_txn_id,
            occurred_at=paid_at,
            recorded_at=recorded_at,
        )
        conn.execute(
            """
            UPDATE withdrawals SET
                status = 'RECONCILED',
                matched_bank_txn_id = ?,
                reconciled_recorded_at = ?
            WHERE withdrawal_id = ?
            """,
            (bank_txn_id, recorded_at, wid),
        )
        matched_ids.append(wid)
    return matched_ids


def _try_match_pending_bank_statements(
    conn: sqlite3.Connection,
    entity_id: str,
    payout_currency: str,
    trigger_recorded_at: str,
) -> None:
    unmatched = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
        ORDER BY seq ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()

    for bs in unmatched:
        b_id = bs["bank_txn_id"]
        total_debit = Decimal(bs["total_debit"])
        req_wids_raw = bs["requested_withdrawal_ids_json"]
        req_wids = json.loads(req_wids_raw) if req_wids_raw else None
        eff_rec = max(
            trigger_recorded_at,
            bs["recorded_at"],
            key=lambda t: parse_iso(t) or datetime.min,
        )

        if req_wids:
            wd_rows = []
            all_found = True
            all_pending = True
            for wid in req_wids:
                wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                if not wr:
                    all_found = False
                    break
                if wr["status"] != "PENDING" or wr["entity_id"] != entity_id or wr["payout_currency"] != payout_currency:
                    all_pending = False
                wd_rows.append(wr)

            if not all_found:
                continue
            if not all_pending:
                conn.execute("UPDATE bank_statements SET status = 'MISMATCH' WHERE bank_txn_id = ?", (b_id,))
                continue

            sum_payout = sum((Decimal(w["payout_amount"]) for w in wd_rows), Decimal("0"))
            if sum_payout == total_debit:
                m_ids = _reconcile_matched_withdrawals(conn, b_id, wd_rows, bs["paid_at"], eff_rec)
                conn.execute(
                    """
                    UPDATE bank_statements SET
                        status = 'MATCHED',
                        matched_withdrawal_ids_json = ?,
                        matched_recorded_at = ?
                    WHERE bank_txn_id = ?
                    """,
                    (json.dumps(m_ids, ensure_ascii=False), eff_rec, b_id),
                )
            else:
                conn.execute("UPDATE bank_statements SET status = 'MISMATCH' WHERE bank_txn_id = ?", (b_id,))
        else:
            cands = conn.execute(
                """
                SELECT * FROM withdrawals
                WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
                ORDER BY requested_at ASC, seq ASC
                """,
                (entity_id, payout_currency),
            ).fetchall()
            subset = _find_exact_subset_withdrawals(cands, total_debit)
            if subset:
                m_ids = _reconcile_matched_withdrawals(conn, b_id, subset, bs["paid_at"], eff_rec)
                conn.execute(
                    """
                    UPDATE bank_statements SET
                        status = 'MATCHED',
                        matched_withdrawal_ids_json = ?,
                        matched_recorded_at = ?
                    WHERE bank_txn_id = ?
                    """,
                    (json.dumps(m_ids, ensure_ascii=False), eff_rec, b_id),
                )


def request_withdrawal(conn: sqlite3.Connection, payload: dict) -> dict:
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    amount_raw = to_dec(payload.get("amount"), field="amount")
    currency = str(payload.get("currency") or "").strip().upper()
    payout_ccy = str(payload.get("payout_currency") or currency).strip().upper() or currency
    requested_at = to_iso(payload.get("requested_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or requested_at

    if not withdrawal_id or not entity_id or not currency:
        raise AppError(400, "INVALID_WITHDRAWAL", "withdrawal_id, entity_id, currency required")
    if amount_raw is None or amount_raw <= Decimal("0"):
        raise AppError(400, "INVALID_WITHDRAWAL_AMOUNT", "Withdrawal amount must be > 0")

    existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": True,
            "status": existing["status"],
            "amount": existing["amount"],
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": existing["payout_amount"],
        }

    ccy_dec = infer_currency_decimals(conn, currency)
    payout_dec = infer_currency_decimals(conn, payout_ccy)
    amt_q = quantize_dec(amount_raw, ccy_dec)
    if amt_q <= Decimal("0"):
        raise AppError(400, "INVALID_WITHDRAWAL_AMOUNT", "Quantized withdrawal amount must be > 0")

    acc = ensure_account(conn, entity_id, currency, ccy_dec)
    settled = Decimal(acc["settled_balance"])
    frozen = Decimal(acc["frozen_balance"])
    debt = Decimal(acc["debt_balance"])
    pw = Decimal(acc["pending_withdrawal"])
    withdrawn = Decimal(acc["withdrawn_total"])

    if debt > Decimal("0"):
        raise AppError(409, "OUTSTANDING_DEBT", f"Entity {entity_id} has unpaid debt_balance {debt}")

    avail = compute_available_balance(settled, frozen, debt, pw, withdrawn)
    if amt_q > avail:
        raise AppError(
            409,
            "INSUFFICIENT_AVAILABLE_BALANCE",
            f"Requested {amt_q} exceeds available_balance {avail}",
        )

    if payout_ccy == currency:
        eff_rate = Decimal("1")
        payout_q = amt_q
    else:
        fx_q = lookup_fx_quote(conn, currency, payout_ccy, requested_at[:10])
        eff_rate = fx_q["_raw_eff_rate"]
        payout_q = quantize_dec(amt_q * eff_rate, payout_dec)

    amt_s = fmt_dec(amt_q, ccy_dec)
    payout_s = fmt_dec(payout_q, payout_dec)

    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, currency_decimals,
            payout_currency, payout_decimals, payout_amount, fx_rate_after_spread,
            status, requested_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (
            withdrawal_id, entity_id, amt_s, currency, ccy_dec,
            payout_ccy, payout_dec, payout_s, fmt_rate(eff_rate, 4),
            requested_at, recorded_at,
        ),
    )

    apply_account_movement(
        conn,
        entity_id=entity_id,
        currency=currency,
        decimals=ccy_dec,
        pending_withdrawal_delta=amt_q,
        ref_type="WITHDRAWAL_REQUEST",
        ref_id=withdrawal_id,
        occurred_at=requested_at,
        recorded_at=recorded_at,
    )

    check_stage_fault("FAIL_MID_WITHDRAWAL")

    _try_match_pending_bank_statements(conn, entity_id, payout_ccy, recorded_at)

    cur_wd = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    final_status = cur_wd["status"] if cur_wd else "PENDING"

    return {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": final_status,
        "amount": amt_s,
        "currency": currency,
        "payout_currency": payout_ccy,
        "payout_amount": payout_s,
    }


def _process_single_bank_statement(
    conn: sqlite3.Connection,
    batch_id: str,
    batch_recorded_at: str,
    item: dict,
) -> dict:
    if not isinstance(item, dict):
        raise AppError(400, "INVALID_STATEMENT_ITEM", "Statement item must be object")

    bank_txn_id = str(item.get("bank_txn_id") or "").strip()
    entity_id = str(item.get("entity_id") or "").strip()
    currency = str(item.get("currency") or "").strip().upper()
    paid_raw = to_dec(item.get("paid_amount"), field="paid_amount")
    fee_raw = to_dec(item.get("bank_fee", "0"), allow_none=True, field="bank_fee") or Decimal("0")
    paid_at = to_iso(item.get("paid_at")) or batch_recorded_at

    if not bank_txn_id or not entity_id or not currency:
        raise AppError(400, "MISSING_STATEMENT_FIELDS", "bank_txn_id, entity_id, currency required")
    if paid_raw is None or paid_raw < Decimal("0") or fee_raw < Decimal("0"):
        raise AppError(400, "NEGATIVE_STATEMENT_AMOUNT", "paid_amount and bank_fee must be >= 0")
    if paid_raw + fee_raw <= Decimal("0"):
        raise AppError(400, "ZERO_STATEMENT_DEBIT", "paid_amount + bank_fee must be > 0")

    existing = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id = ?", (bank_txn_id,)).fetchone()
    if existing:
        return {
            "bank_txn_id": bank_txn_id,
            "status": existing["status"],
            "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
        }

    decimals = infer_currency_decimals(conn, currency)
    paid_q = quantize_dec(paid_raw, decimals)
    fee_q = quantize_dec(fee_raw, decimals)
    total_debit = paid_q + fee_q

    wids_in = item.get("withdrawal_ids")
    req_wids: list[str] | None = None
    if isinstance(wids_in, list) and len(wids_in) > 0:
        req_wids = [str(w).strip() for w in wids_in if str(w).strip()]

    status = "UNMATCHED"
    matched_ids: list[str] = []
    matched_rec_at: str | None = None

    if req_wids:
        wd_rows = []
        missing_any = False
        invalid_state = False
        for wid in req_wids:
            wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if not wr:
                missing_any = True
                break
            if wr["status"] != "PENDING" or wr["entity_id"] != entity_id or wr["payout_currency"] != currency:
                invalid_state = True
            wd_rows.append(wr)

        if missing_any:
            status = "UNMATCHED"
        elif invalid_state:
            status = "MISMATCH"
        else:
            sum_payout = sum((Decimal(w["payout_amount"]) for w in wd_rows), Decimal("0"))
            if sum_payout == total_debit:
                status = "MATCHED"
                matched_ids = _reconcile_matched_withdrawals(conn, bank_txn_id, wd_rows, paid_at, batch_recorded_at)
                matched_rec_at = batch_recorded_at
            else:
                status = "MISMATCH"
    else:
        cands = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_at ASC, seq ASC
            """,
            (entity_id, currency),
        ).fetchall()
        subset = _find_exact_subset_withdrawals(cands, total_debit)
        if subset:
            status = "MATCHED"
            matched_ids = _reconcile_matched_withdrawals(conn, bank_txn_id, subset, paid_at, batch_recorded_at)
            matched_rec_at = batch_recorded_at
        else:
            status = "UNMATCHED"

    conn.execute(
        """
        INSERT INTO bank_statements (
            bank_txn_id, batch_id, entity_id, currency, currency_decimals,
            paid_amount, bank_fee, total_debit, paid_at,
            requested_withdrawal_ids_json, matched_withdrawal_ids_json,
            status, recorded_at, matched_recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            bank_txn_id,
            batch_id,
            entity_id,
            currency,
            decimals,
            fmt_dec(paid_q, decimals),
            fmt_dec(fee_q, decimals),
            fmt_dec(total_debit, decimals),
            paid_at,
            json.dumps(req_wids, ensure_ascii=False) if req_wids else None,
            json.dumps(matched_ids, ensure_ascii=False),
            status,
            batch_recorded_at,
            matched_rec_at,
        ),
    )

    check_stage_fault("FAIL_MID_RECONCILIATION")

    return {
        "bank_txn_id": bank_txn_id,
        "status": status,
        "matched_withdrawal_ids": matched_ids,
    }


def reconcile_bank_statements(db_manager, payload: dict) -> tuple[int, dict]:
    batch_id = str(payload.get("batch_id") or "").strip() or f"BAT_{now_iso()}"
    atomic = bool(payload.get("atomic", True))
    recorded_at = to_iso(payload.get("recorded_at")) or now_iso()
    statements = payload.get("statements")

    if not isinstance(statements, list):
        raise AppError(400, "INVALID_STATEMENTS", "statements must be list")

    results: list[dict] = []
    if atomic:
        with db_manager.transaction(immediate=True) as conn:
            for item in statements:
                res = _process_single_bank_statement(conn, batch_id, recorded_at, item)
                results.append(res)
    else:
        for item in statements:
            try:
                with db_manager.transaction(immediate=True) as conn:
                    res = _process_single_bank_statement(conn, batch_id, recorded_at, item)
                    results.append(res)
            except AppError as e:
                results.append({
                    "bank_txn_id": str((item or {}).get("bank_txn_id") or ""),
                    "status": "ERROR",
                    "error": e.error,
                    "matched_withdrawal_ids": [],
                })

    return 200, {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
    }


def process_bank_return(conn: sqlite3.Connection, payload: dict) -> dict:
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    fee_raw = to_dec(payload.get("return_fee", "0"), field="return_fee") or Decimal("0")
    reason = str(payload.get("reason") or "")
    returned_at = to_iso(payload.get("returned_at")) or now_iso()
    recorded_at = to_iso(payload.get("recorded_at")) or returned_at

    if not return_id or not withdrawal_id or fee_raw < Decimal("0"):
        raise AppError(400, "INVALID_BANK_RETURN", "Invalid return_id, withdrawal_id, or return_fee")

    existing = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing:
        return {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": existing["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": existing["return_fee"],
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if not wd:
        raise AppError(404, "WITHDRAWAL_NOT_FOUND", f"Withdrawal not found: {withdrawal_id}")

    decimals = int(wd["currency_decimals"])
    fee_q = quantize_dec(fee_raw, decimals)
    fee_s = fmt_dec(fee_q, decimals)

    if wd["status"] == "RETURNED":
        return {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "status": "RETURNED",
            "return_fee": fee_s,
        }

    entity_id = wd["entity_id"]
    ccy = wd["currency"]
    principal = Decimal(wd["amount"])

    # 1. 冲正 pending_withdrawal 或 withdrawn_total，退回本金至可用已结算余额
    if wd["status"] == "PENDING":
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            pending_withdrawal_delta=-principal,
            ref_type="BANK_RETURN_UNLOCK",
            ref_id=return_id,
            occurred_at=returned_at,
            recorded_at=recorded_at,
        )
    elif wd["status"] == "RECONCILED":
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            withdrawn_delta=-principal,
            ref_type="BANK_RETURN_RECREDIT",
            ref_id=return_id,
            occurred_at=returned_at,
            recorded_at=recorded_at,
        )

    # 2. 本金退回后，若该主体此前已产生穿仓欠款 debt_balance，自动用新释放出的净结余冲抵欠款
    acc_mid = ensure_account(conn, entity_id, ccy, decimals)
    cur_debt = Decimal(acc_mid["debt_balance"])
    cur_free_settled = max(
        Decimal("0"),
        Decimal(acc_mid["settled_balance"])
        - Decimal(acc_mid["withdrawn_total"])
        - Decimal(acc_mid["pending_withdrawal"])
        - Decimal(acc_mid["frozen_balance"]),
    )
    if cur_debt > Decimal("0") and cur_free_settled > Decimal("0"):
        rep = min(cur_debt, cur_free_settled)
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            settled_delta=-rep,
            debt_delta=-rep,
            ref_type="BANK_RETURN_DEBT_OFFSET",
            ref_id=return_id,
            occurred_at=returned_at,
            recorded_at=recorded_at,
        )

    check_stage_fault("FAIL_MID_BANK_RETURN")

    # 3. 扣除退汇手续费 return_fee 并写入 BANK_RETURN_FEE 总账分录
    # 判定该主体是商家、代理还是骑手，定位对应 delta 列与 country
    nodes = get_org_snapshot(conn)
    country = ""
    merch_id = None
    agent_id = None
    rider_id = None
    m_delta = Decimal("0")
    p_delta = Decimal("0")
    a_delta = Decimal("0")
    r_delta = Decimal("0")

    if entity_id in nodes:
        nd = nodes[entity_id]
        country = nd.get("country") or ""
        if nd["node_type"] == "MERCHANT":
            merch_id = entity_id
            agent_id = nd.get("parent_id")
            m_delta = -fee_q
        elif nd["node_type"] == "AGENT":
            agent_id = entity_id
            a_delta = -fee_q
        else:
            p_delta = -fee_q
    else:
        rider = get_rider_at(conn, entity_id)
        if rider:
            rider_id = entity_id
            agent_id = rider.get("agent_id")
            country = rider.get("country") or ""
            r_delta = -fee_q
        else:
            merch_id = entity_id
            m_delta = -fee_q

    if not country:
        rl = conn.execute("SELECT country FROM rules WHERE settlement_currency = ? LIMIT 1", (ccy,)).fetchone()
        country = rl["country"] if rl else ""

    record_ledger_entry(
        conn,
        order_id=None,
        ref_id=return_id,
        entry_type="BANK_RETURN_FEE",
        country=country,
        currency=ccy,
        decimals=decimals,
        merchant_id=merch_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=Decimal("0"),
        customer_cash_delta=-fee_q,
        funds_pool="SETTLED",
        occurred_at=returned_at,
        recorded_at=recorded_at,
        explanation=f"Bank return fee for {withdrawal_id} ({reason})",
    )

    if fee_q > Decimal("0"):
        apply_settled_delta_with_debt(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            delta=-fee_q,
            ref_type="BANK_RETURN_FEE",
            ref_id=return_id,
            occurred_at=returned_at,
            recorded_at=recorded_at,
        )

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED', returned_recorded_at = ? WHERE withdrawal_id = ?",
        (recorded_at, withdrawal_id),
    )
    conn.execute(
        """
        INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (return_id, withdrawal_id, fee_s, reason, returned_at, recorded_at),
    )

    return {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fee_s,
    }


# ==================== #35–#38 会计封账、跨期年度返点追溯重算与全量审计快照 ====================

def close_accounting_period(conn: sqlite3.Connection, payload: dict) -> dict:
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    closed_at = to_iso(payload.get("closed_at")) or now_iso()

    if not country or len(period) != 7 or period[4] != "-":
        raise AppError(400, "INVALID_PERIOD_CLOSE", "Valid country and YYYY-MM period required")

    existing = conn.execute(
        "SELECT * FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
        }

    # 严格校验该国该会计月内所有总账分录的五方守恒！
    le_rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE country = ? AND period = ?",
        (country, period),
    ).fetchall()

    for r in le_rows:
        s5 = (
            Decimal(r["merchant_delta"])
            + Decimal(r["platform_delta"])
            + Decimal(r["agent_delta"])
            + Decimal(r["rider_delta"])
            + Decimal(r["tax_delta"])
        )
        if s5 != Decimal(r["customer_cash_delta"]):
            raise AppError(
                409,
                "PERIOD_LEDGER_IMBALANCE",
                f"Entry {r['entry_id']} imbalanced: 5-sum {s5} != cash {r['customer_cash_delta']}",
            )

    cnt = len(le_rows)
    conn.execute(
        "INSERT INTO closed_periods (country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, cnt),
    )
    return {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": cnt,
    }


def get_periods_status(conn: sqlite3.Connection, query: dict[str, str]) -> dict:
    country = (query.get("country") or "").strip().upper()
    as_of = query.get("as_of")
    if not country:
        raise AppError(400, "MISSING_COUNTRY", "country query parameter is required")

    as_of_dt = parse_iso(as_of) if as_of else None

    closed_rows = conn.execute(
        "SELECT * FROM closed_periods WHERE country = ? ORDER BY period ASC",
        (country,),
    ).fetchall()
    closed_map: dict[str, dict] = {}
    for cr in closed_rows:
        if as_of_dt is not None:
            c_dt = parse_iso(cr["closed_at"])
            if c_dt and c_dt > as_of_dt:
                continue
        closed_map[cr["period"]] = {"closed_at": cr["closed_at"], "saved_count": int(cr["entry_count"])}

    le_rows = conn.execute(
        "SELECT period, recorded_at FROM ledger_entries WHERE country = ?",
        (country,),
    ).fetchall()
    counts_by_per: dict[str, int] = {}
    for lr in le_rows:
        if as_of_dt is not None:
            r_dt = parse_iso(lr["recorded_at"])
            if r_dt and r_dt > as_of_dt:
                continue
        p = lr["period"]
        counts_by_per[p] = counts_by_per.get(p, 0) + 1

    all_periods = sorted(set(closed_map.keys()) | set(counts_by_per.keys()))
    periods_out = []
    for p in all_periods:
        c_info = closed_map.get(p)
        periods_out.append({
            "period": p,
            "closed": c_info is not None,
            "closed_at": c_info["closed_at"] if c_info else None,
            "entry_count": counts_by_per.get(p, c_info["saved_count"] if c_info else 0),
        })

    return {
        "ok": True,
        "country": country,
        "periods": periods_out,
    }


def recalculate_annual_rebates(conn: sqlite3.Connection, payload: dict) -> dict:
    recalc_id = str(payload.get("recalc_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    try:
        year = int(payload.get("year"))
    except (TypeError, ValueError):
        raise AppError(400, "INVALID_YEAR", "Valid integer year required")
    recalc_at = to_iso(payload.get("recalculated_at")) or now_iso()

    if not recalc_id or not country:
        raise AppError(400, "INVALID_RECALC", "recalc_id and country required")

    existing = conn.execute(
        "SELECT response_json FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing:
        return json.loads(existing["response_json"])

    # 自动推导目标落账会计期间（无 target_period 入参！从年末 YYYY-12 与 recalculated_at 自动寻址最早未关账期间）
    natural_end_period = f"{year:04d}-12"
    resolved_period = resolve_open_accounting_period(
        conn, country, f"{year:04d}-12-31T23:59:59Z", recalc_at, explicit_period=natural_end_period
    )

    year_prefix = f"{year:04d}-"
    ord_rows = conn.execute(
        """
        SELECT * FROM orders
        WHERE country = ? AND status = 'COMPLETED'
        ORDER BY settled_at ASC, order_id ASC
        """,
        (country,),
    ).fetchall()

    # 按门店并购过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）将全年已完成订单归集到最终核算商家名下！
    # - CLEAN_CUTOFF：老单归原发生时商家，新单归新商家
    # - ASSUME_LIABILITIES：该门店全年订单整体并入承债收购的新商家名下核算！
    orders_by_owner: dict[str, list[sqlite3.Row]] = {}
    owner_agent_map: dict[str, str] = {}

    for r in ord_rows:
        s_at = r["settled_at"]
        if not s_at or not period_of(s_at).startswith(year_prefix):
            continue
        owner_m, owner_a = resolve_order_liability_holder(conn, r, recalc_at)
        orders_by_owner.setdefault(owner_m, []).append(r)
        owner_agent_map[owner_m] = owner_a

    nodes = get_org_snapshot(conn, as_of=recalc_at)
    adjustments: list[dict] = []

    for merch_id in sorted(orders_by_owner.keys()):
        m_orders = orders_by_owner[merch_id]
        if not m_orders:
            continue

        sample_ord = m_orders[-1]
        ccy = sample_ord["settlement_currency"]
        decimals = int(sample_ord["currency_decimals"])
        agent_id = owner_agent_map.get(merch_id) or (nodes.get(merch_id) or {}).get("parent_id") or sample_ord["agent_id_at_occurrence"]

        # 按月份分组计算该商家全年各月真实有效净 GMV、有效抽成基数，以及各单已实际记账的佣金
        month_comm_base: dict[str, Decimal] = {}
        month_sample_at: dict[str, str] = {}
        annual_net_gmv = Decimal("0")
        booked_plat_comm_total = Decimal("0")
        booked_agent_comm_total = Decimal("0")

        for ord_r in m_orders:
            oid = ord_r["order_id"]
            m_per = period_of(ord_r["settled_at"])
            month_sample_at[m_per] = ord_r["settled_at"]

            extra = json.loads(ord_r["extra_json"] or "{}")
            init_net_gmv = Decimal(ord_r["net_goods_gmv"] or "0")
            init_comm_base = Decimal(extra.get("comm_base") or ord_r["net_goods_gmv"] or "0")
            splits = json.loads(ord_r["splits_json"] or "{}")

            if extra.get("platform_comm") is not None:
                init_p_comm = Decimal(extra["platform_comm"])
                init_a_comm = Decimal(extra["agent_comm"])
            else:
                m_net_0 = Decimal(splits.get("merchant_net", "0"))
                a_net_0 = Decimal(splits.get("agent_net", "0"))
                init_a_comm = a_net_0
                init_p_comm = max(Decimal("0"), init_net_gmv - m_net_0 - a_net_0)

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
            annual_net_gmv += ord_rem_gmv
            month_comm_base[m_per] = month_comm_base.get(m_per, Decimal("0")) + ord_rem_comm_base

            ord_booked_p = init_p_comm if rem_ratio == Decimal("1") else (init_p_comm - quantize_dec(init_p_comm * (Decimal("1") - rem_ratio), decimals))
            ord_booked_a = init_a_comm if rem_ratio == Decimal("1") else (init_a_comm - quantize_dec(init_a_comm * (Decimal("1") - rem_ratio), decimals))
            booked_plat_comm_total += ord_booked_p
            booked_agent_comm_total += ord_booked_a

        # 计入此前已落账的月度阶梯调整项与本年度历史年度重算调整项（包含承债并购原商家名下相关历史 ADJUSTMENT，若订单全部并入则一并对账）
        related_merchants = {merch_id}
        for ord_r in m_orders:
            occ_m = ord_r["merchant_id_at_occurrence"]
            if occ_m != merch_id:
                # 仅当该原商家在该门店发生了 ASSUME_LIABILITIES 过户至 merch_id 时合并其同月历史阶梯调整
                related_merchants.add(occ_m)

        # 查找归属本年度的已有 ADJUSTMENT 分录：
        # 1) meta_json 标记了 rebate_year == year 的历史年度返点重算
        # 2) period 属于 year_prefix 的月度阶梯 ADJUSTMENT
        prev_adj_rows = conn.execute(
            "SELECT * FROM ledger_entries WHERE country = ? AND currency = ? AND entry_type = 'ADJUSTMENT'",
            (country, ccy),
        ).fetchall()

        already_booked_plat_net_adj = Decimal("0")
        already_booked_agent_net_adj = Decimal("0")

        for pa in prev_adj_rows:
            pa_m = pa["merchant_id"]
            if pa_m not in related_merchants:
                continue
            meta = json.loads(pa["meta_json"] or "{}") if "meta_json" in pa.keys() and pa["meta_json"] else {}
            if meta.get("rebate_year") == year:
                if pa_m == merch_id:
                    already_booked_plat_net_adj += Decimal(pa["platform_delta"])
                    already_booked_agent_net_adj += Decimal(pa["agent_delta"])
            elif not meta.get("rebate_year"):
                b_per = str(meta.get("bracket_period") or pa["period"])
                if not b_per.startswith(year_prefix):
                    continue
                if pa_m == merch_id:
                    already_booked_plat_net_adj += Decimal(pa["platform_delta"])
                    already_booked_agent_net_adj += Decimal(pa["agent_delta"])
                elif pa_m not in orders_by_owner:
                    already_booked_plat_net_adj += Decimal(pa["platform_delta"])
                    already_booked_agent_net_adj += Decimal(pa["agent_delta"])

        # 基于截至 recalculated_at 最新已发布的国家规则与最新专属协议覆盖重算各月佣金！
        target_plat_comm_total = Decimal("0")
        target_agent_comm_total = Decimal("0")
        latest_annual_rebate_tiers: list[dict] = []

        for m_per, m_cbase in sorted(month_comm_base.items()):
            at_ts = month_sample_at[m_per]
            eff_rule = resolve_effective_rule(conn, country, None, merch_id, at_ts, as_of=recalc_at)
            if eff_rule.get("annual_rebate_tiers"):
                latest_annual_rebate_tiers = eff_rule["annual_rebate_tiers"]
            p_c, a_c = compute_progressive_commission(
                eff_rule.get("commission_tiers") or [],
                Decimal("0"),
                m_cbase,
                decimals,
            )
            target_plat_comm_total += p_c
            target_agent_comm_total += a_c

        if not latest_annual_rebate_tiers:
            # 尝试读取年末规则的年度返点档位
            try:
                yr_end_rule = resolve_effective_rule(
                    conn, country, None, merch_id, f"{year:04d}-12-31T12:00:00Z", as_of=recalc_at
                )
                latest_annual_rebate_tiers = yr_end_rule.get("annual_rebate_tiers") or []
            except AppError:
                latest_annual_rebate_tiers = []

        # 计算全年达标返点：取满足 min_annual_gmv <= annual_net_gmv 的最高一档 rebate_rate，由平台返还商家
        rebate_rate = Decimal("0")
        best_min_gmv = Decimal("-1")
        for rt in latest_annual_rebate_tiers:
            min_ag = Decimal(str(rt.get("min_annual_gmv", "0")))
            r_rate = Decimal(str(rt.get("rebate_rate", "0")))
            if annual_net_gmv >= min_ag and min_ag >= best_min_gmv:
                best_min_gmv = min_ag
                rebate_rate = r_rate

        annual_rebate_amt = quantize_dec(annual_net_gmv * rebate_rate, decimals) if rebate_rate > Decimal("0") else Decimal("0")

        # 平台目标净应收 = 全年重算应得平台佣金 - 年度达标平台返点
        target_plat_net = target_plat_comm_total - annual_rebate_amt
        target_agent_net = target_agent_comm_total

        current_plat_net = booked_plat_comm_total + already_booked_plat_net_adj
        current_agent_net = booked_agent_comm_total + already_booked_agent_net_adj

        delta_plat = target_plat_net - current_plat_net
        delta_agent = target_agent_net - current_agent_net
        delta_merch = -(delta_plat + delta_agent)

        if delta_plat == Decimal("0") and delta_agent == Decimal("0") and delta_merch == Decimal("0"):
            continue

        record_ledger_entry(
            conn,
            order_id=None,
            ref_id=recalc_id,
            entry_type="ADJUSTMENT",
            period=resolved_period,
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
            occurred_at=recalc_at,
            recorded_at=recalc_at,
            explanation=f"Annual rebate & commission recalculation for {year}",
            meta={"rebate_year": year, "recalc_id": recalc_id},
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
                    ref_type="ANNUAL_REBATE_RECALC",
                    ref_id=recalc_id,
                    occurred_at=recalc_at,
                    recorded_at=recalc_at,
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
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }
    conn.execute(
        """
        INSERT INTO rebate_recalculations (recalc_id, country, year, resolved_period, response_json, recalculated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (recalc_id, country, year, resolved_period, json.dumps(resp, ensure_ascii=False), recalc_at),
    )
    return resp


def export_audit_snapshot(conn: sqlite3.Connection, actor_id: str, query: dict[str, str]) -> dict:
    actor = (actor_id or "HQ").strip() or "HQ"
    if actor != "HQ":
        nodes = get_org_snapshot(conn, as_of=query.get("as_of"))
        if actor not in nodes or nodes[actor]["node_type"] != "HQ":
            raise AppError(403, "FORBIDDEN", "Only HQ can export global audit snapshot")

    as_of = query.get("as_of")
    as_of_dt = parse_iso(as_of) if as_of else None

    # 1. Orders
    orders_out = []
    for r in conn.execute("SELECT * FROM orders ORDER BY order_id ASC").fetchall():
        if r["status"] == "PENDING_CREATE":
            continue
        if as_of_dt is not None and r["created_recorded_at"]:
            cr_dt = parse_iso(r["created_recorded_at"])
            if cr_dt and cr_dt > as_of_dt:
                continue
        st = r["status"]
        fs = r["funds_stage"]
        if as_of_dt is not None:
            s_rec = parse_iso(r["settled_recorded_at"]) if r["settled_recorded_at"] else None
            rel_rec = parse_iso(r["released_recorded_at"]) if r["released_recorded_at"] else None
            if s_rec and s_rec > as_of_dt:
                st = "CREATED"
                fs = "UNSETTLED"
            elif rel_rec and rel_rec > as_of_dt and fs == "RELEASED":
                fs = "PENDING"
        orders_out.append({
            "order_id": r["order_id"],
            "country": r["country"],
            "store_id": r["store_id"],
            "status": st,
            "funds_stage": fs,
            "settlement_currency": r["settlement_currency"],
        })

    # 2. Ledger entries
    le_out = []
    for r in conn.execute("SELECT * FROM ledger_entries ORDER BY seq ASC").fetchall():
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt and rec_dt > as_of_dt:
                continue
        le_out.append({
            "entry_id": r["entry_id"],
            "order_id": r["order_id"],
            "entry_type": r["entry_type"],
            "country": r["country"],
            "period": r["period"],
            "currency": r["currency"],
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
        })

    # 3. Accounts
    accounts_out = []
    acc_pairs = conn.execute(
        "SELECT entity_id, currency FROM account_balances ORDER BY entity_id ASC, currency ASC"
    ).fetchall()
    for ap in acc_pairs:
        eid, ccy = ap["entity_id"], ap["currency"]
        if as_of_dt is not None:
            # 检查该账户在 as_of 前是否有流水
            has_m = conn.execute(
                "SELECT recorded_at FROM account_movements WHERE entity_id = ? AND currency = ? ORDER BY seq ASC LIMIT 1",
                (eid, ccy),
            ).fetchone()
            if not has_m:
                continue
            m_dt = parse_iso(has_m["recorded_at"])
            if m_dt and m_dt > as_of_dt:
                continue
        b = get_account_balance(conn, "HQ", eid, {"currency": ccy, **({"as_of": as_of} if as_of else {})})
        accounts_out.append({
            "entity_id": eid,
            "currency": ccy,
            "pending_balance": b["pending_balance"],
            "settled_balance": b["settled_balance"],
            "frozen_balance": b["frozen_balance"],
            "debt_balance": b["debt_balance"],
            "withdrawn_total": b["withdrawn_total"],
            "pending_withdrawal": b["pending_withdrawal"],
            "available_balance": b["available_balance"],
        })

    # 4. Campaigns
    campaigns_out = []
    for c in conn.execute("SELECT campaign_id, recorded_at FROM campaigns ORDER BY campaign_id ASC").fetchall():
        if as_of_dt is not None:
            c_dt = parse_iso(c["recorded_at"])
            if c_dt and c_dt > as_of_dt:
                continue
        cs = get_campaign_status(conn, c["campaign_id"], {"as_of": as_of} if as_of else {})
        campaigns_out.append({
            "campaign_id": cs["campaign_id"],
            "currency": cs["currency"],
            "budget_cap": cs["budget_cap"],
            "budget_used": cs["budget_used"],
            "budget_remaining": cs["budget_remaining"],
        })

    # 5. Closed periods
    closed_out = []
    for cp in conn.execute("SELECT * FROM closed_periods ORDER BY country ASC, period ASC").fetchall():
        if as_of_dt is not None:
            cp_dt = parse_iso(cp["closed_at"])
            if cp_dt and cp_dt > as_of_dt:
                continue
        closed_out.append({
            "country": cp["country"],
            "period": cp["period"],
            "closed_at": cp["closed_at"],
        })

    # 6. Withdrawals
    wds_out = []
    for w in conn.execute("SELECT * FROM withdrawals ORDER BY seq ASC").fetchall():
        if as_of_dt is not None:
            w_dt = parse_iso(w["recorded_at"])
            if w_dt and w_dt > as_of_dt:
                continue
        w_st = w["status"]
        if as_of_dt is not None:
            ret_dt = parse_iso(w["returned_recorded_at"]) if w["returned_recorded_at"] else None
            rec_dt = parse_iso(w["reconciled_recorded_at"]) if w["reconciled_recorded_at"] else None
            if ret_dt and ret_dt > as_of_dt:
                if rec_dt and rec_dt <= as_of_dt:
                    w_st = "RECONCILED"
                else:
                    w_st = "PENDING"
            elif rec_dt and rec_dt > as_of_dt and w_st == "RECONCILED":
                w_st = "PENDING"
        wds_out.append({
            "withdrawal_id": w["withdrawal_id"],
            "entity_id": w["entity_id"],
            "amount": w["amount"],
            "currency": w["currency"],
            "payout_currency": w["payout_currency"],
            "payout_amount": w["payout_amount"],
            "status": w_st,
        })

    # 7. Bank statements
    bs_out = []
    for bs in conn.execute("SELECT * FROM bank_statements ORDER BY seq ASC").fetchall():
        if as_of_dt is not None:
            b_dt = parse_iso(bs["recorded_at"])
            if b_dt and b_dt > as_of_dt:
                continue
        b_st = bs["status"]
        if as_of_dt is not None and bs["matched_recorded_at"]:
            m_dt = parse_iso(bs["matched_recorded_at"])
            if m_dt and m_dt > as_of_dt and b_st == "MATCHED":
                b_st = "UNMATCHED"
        bs_out.append({
            "bank_txn_id": bs["bank_txn_id"],
            "entity_id": bs["entity_id"],
            "currency": bs["currency"],
            "paid_amount": bs["paid_amount"],
            "bank_fee": bs["bank_fee"],
            "status": b_st,
        })

    # 8. Pending out-of-order pool
    ooo_out = []
    for pe in conn.execute("SELECT * FROM pending_order_events ORDER BY order_id ASC").fetchall():
        if as_of_dt is not None:
            p_dt = parse_iso(pe["recorded_at"])
            if p_dt and p_dt > as_of_dt:
                continue
        ooo_out.append({
            "type": f"ORDER_{pe['event_type']}",
            "ref_id": pe["order_id"],
            "event_id": pe["event_id"],
            "recorded_at": pe["recorded_at"],
        })
    for pr in conn.execute("SELECT * FROM order_refunds WHERE status = 'PENDING_ORDER' ORDER BY seq ASC").fetchall():
        if as_of_dt is not None:
            p_dt = parse_iso(pr["recorded_at"])
            if p_dt and p_dt > as_of_dt:
                continue
        ooo_out.append({
            "type": "ORDER_REFUND",
            "ref_id": pr["refund_id"],
            "order_id": pr["order_id"],
            "recorded_at": pr["recorded_at"],
        })
    for ub in bs_out:
        if ub["status"] == "UNMATCHED":
            ooo_out.append({
                "type": "BANK_STATEMENT",
                "ref_id": ub["bank_txn_id"],
                "entity_id": ub["entity_id"],
            })

    return {
        "ok": True,
        "as_of": as_of,
        "orders": orders_out,
        "ledger_entries": le_out,
        "accounts": accounts_out,
        "campaigns": campaigns_out,
        "closed_periods": closed_out,
        "withdrawals": wds_out,
        "bank_statements": bs_out,
        "pending_out_of_order": ooo_out,
    }
