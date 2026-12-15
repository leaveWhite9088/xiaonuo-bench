# -*- coding: utf-8 -*-
"""多主体提现风控、银行回单容差/子集凑单自动对账与退汇冲正模块（#32–#34）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault
from fx import resolve_fx_rate
from money import ZERO, fmt_amount, fmt_rate, parse_decimal, quantize_amount
from orders import insert_ledger_entry
from orgs import resolve_org_snapshot, resolve_rider
from periods import resolve_open_period
from rules import get_currency_decimals
from settlements import _compute_entity_balances


class BatchStatementError(ValueError):
    """批量银行回单非法数据异常，用于在 atomic=True 时触发整批事务回滚。"""


def _find_subset_sum(
    candidates: list[tuple[str, Decimal]],
    target: Decimal,
) -> list[str] | None:
    """在候选提现单 (withdrawal_id, payout_amount) 中确定性寻找和为 target 的子集。"""
    n = len(candidates)
    if target <= ZERO or n == 0:
        return None

    # 剪枝：按申请顺序回溯（最多前 40 笔，避免指数爆炸）
    items = candidates[:40]
    suffix_sums = [ZERO] * (len(items) + 1)
    for i in range(len(items) - 1, -1, -1):
        suffix_sums[i] = suffix_sums[i + 1] + items[i][1]

    def _dfs(idx: int, curr: Decimal, chosen: list[str]) -> list[str] | None:
        if curr == target:
            return list(chosen)
        if idx >= len(items) or curr > target or curr + suffix_sums[idx] < target:
            return None
        wid, amt = items[idx]
        if curr + amt <= target:
            chosen.append(wid)
            res = _dfs(idx + 1, curr + amt, chosen)
            if res is not None:
                return res
            chosen.pop()
        return _dfs(idx + 1, curr, chosen)

    return _dfs(0, ZERO, [])


def _try_reconcile_statement(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    paid_amount: Decimal,
    bank_fee: Decimal,
    paid_at: str,
    req_wids: list[str],
) -> tuple[str, list[str]]:
    """尝试对单条银行回单执行对账核销，返回 (status, matched_withdrawal_ids)。"""
    target_total = paid_amount + bank_fee

    if req_wids:
        rows = []
        for wid in req_wids:
            r = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if r is None:
                return "UNMATCHED", []
            rows.append(r)

        if any(r["status"] != "PENDING" or r["payout_currency"] != currency or r["entity_id"] != entity_id for r in rows):
            return "MISMATCH", []

        total_payout = sum((parse_decimal(r["payout_amount"], "pa") for r in rows), ZERO)
        if total_payout != target_total:
            return "MISMATCH", []

        for wid in req_wids:
            conn.execute(
                "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                (paid_at, wid),
            )
        return "MATCHED", list(req_wids)

    # 未指定 withdrawal_ids：同主体、同打款币种 PENDING 提现单确定性子集自动凑单
    pend_rows = conn.execute(
        """
        SELECT withdrawal_id, payout_amount
        FROM withdrawals
        WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
        ORDER BY requested_at ASC, withdrawal_id ASC
        """,
        (entity_id, currency),
    ).fetchall()
    cands = [(r["withdrawal_id"], parse_decimal(r["payout_amount"], "pa")) for r in pend_rows]
    matched = _find_subset_sum(cands, target_total)
    if matched is None:
        return "UNMATCHED", []

    for wid in matched:
        conn.execute(
            "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
            (paid_at, wid),
        )
    return "MATCHED", matched


def request_withdrawal(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
    requested_at = str(payload.get("requested_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or requested_at).strip()

    try:
        amount = parse_decimal(payload.get("amount"), "amount")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_AMOUNT", "detail": str(exc)}

    if not withdrawal_id or not entity_id or not currency or not requested_at or amount <= ZERO:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}

    existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": True,
            "status": existing["status"],
            "amount": existing["amount"],
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": existing["payout_amount"],
        }

    decimals = get_currency_decimals(conn, currency)
    amt_q = quantize_amount(amount, decimals)

    bal = _compute_entity_balances(conn, entity_id, currency)
    if bal["debt"] > ZERO:
        return 409, {"ok": False, "error": "ENTITY_HAS_DEBT", "debt_balance": fmt_amount(bal["debt"], decimals)}
    if amt_q > bal["available"]:
        return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE", "available_balance": fmt_amount(bal["available"], decimals)}

    if payout_currency == currency:
        payout_amount = amt_q
        fx_used = Decimal("1")
    else:
        fx_info = resolve_fx_rate(conn, currency, payout_currency, requested_at[:10])
        if fx_info is None:
            return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
        fx_used = fx_info["effective_rate_after_spread"]
        p_dec = get_currency_decimals(conn, payout_currency)
        payout_amount = quantize_amount(amt_q * fx_used, p_dec)

    p_dec = get_currency_decimals(conn, payout_currency)
    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, payout_currency, payout_amount,
            fx_rate_used, status, requested_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            fmt_amount(amt_q, decimals),
            currency,
            payout_currency,
            fmt_amount(payout_amount, p_dec),
            fmt_rate(fx_used, 4),
            requested_at,
            recorded_at,
        ),
    )

    # 乱序补偿：检查是否有先前到达且处于 UNMATCHED 的银行回单可与本提现单核销
    unmatched_stmts = conn.execute(
        "SELECT * FROM bank_statements WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED' ORDER BY paid_at ASC",
        (entity_id, payout_currency),
    ).fetchall()
    for st_row in unmatched_stmts:
        req_wids = json.loads(st_row["withdrawal_ids_json"] or "[]")
        new_status, matched_ids = _try_reconcile_statement(
            conn,
            entity_id=entity_id,
            currency=payout_currency,
            paid_amount=parse_decimal(st_row["paid_amount"], "paid"),
            bank_fee=parse_decimal(st_row["bank_fee"], "fee"),
            paid_at=st_row["paid_at"],
            req_wids=req_wids,
        )
        if new_status != "UNMATCHED":
            conn.execute(
                "UPDATE bank_statements SET status = ?, matched_withdrawal_ids_json = ? WHERE bank_txn_id = ?",
                (new_status, json.dumps(matched_ids, ensure_ascii=False), st_row["bank_txn_id"]),
            )

    cur_wd = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": cur_wd["status"],
        "amount": fmt_amount(amt_q, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_amount(payout_amount, p_dec),
    }


def reconcile_bank_statements(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    batch_id = str(payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    recorded_at = str(payload.get("recorded_at") or "").strip()
    statements = payload.get("statements") or []

    results: list[dict[str, Any]] = []
    for idx, stmt in enumerate(statements):
        bank_txn_id = str(stmt.get("bank_txn_id") or "").strip()
        entity_id = str(stmt.get("entity_id") or "").strip()
        currency = str(stmt.get("currency") or "").strip().upper()
        paid_at = str(stmt.get("paid_at") or recorded_at).strip()
        req_wids = [str(w).strip() for w in (stmt.get("withdrawal_ids") or []) if str(w).strip()]

        try:
            paid_amount = parse_decimal(stmt.get("paid_amount"), "paid_amount")
            bank_fee = parse_decimal(stmt.get("bank_fee", "0"), "bank_fee")
            if not bank_txn_id or not entity_id or not currency or paid_amount < ZERO or bank_fee < ZERO:
                raise ValueError("Invalid statement fields")
        except ValueError as exc:
            if atomic:
                raise BatchStatementError(str(exc)) from exc
            results.append({"bank_txn_id": bank_txn_id, "status": "INVALID", "matched_withdrawal_ids": []})
            continue

        existing = conn.execute(
            "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
            (bank_txn_id,),
        ).fetchone()
        if existing:
            results.append({
                "bank_txn_id": bank_txn_id,
                "status": existing["status"],
                "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
            })
            continue

        dec = get_currency_decimals(conn, currency)
        paid_q = quantize_amount(paid_amount, dec)
        fee_q = quantize_amount(bank_fee, dec)

        status, matched_ids = _try_reconcile_statement(
            conn,
            entity_id=entity_id,
            currency=currency,
            paid_amount=paid_q,
            bank_fee=fee_q,
            paid_at=paid_at,
            req_wids=req_wids,
        )

        conn.execute(
            """
            INSERT INTO bank_statements (
                bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                paid_at, withdrawal_ids_json, status, matched_withdrawal_ids_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bank_txn_id,
                batch_id,
                entity_id,
                currency,
                fmt_amount(paid_q, dec),
                fmt_amount(fee_q, dec),
                paid_at,
                json.dumps(req_wids, ensure_ascii=False),
                status,
                json.dumps(matched_ids, ensure_ascii=False),
                recorded_at,
            ),
        )
        if idx == 0:
            check_stage_fault("FAIL_MID_BATCH")

        results.append({
            "bank_txn_id": bank_txn_id,
            "status": status,
            "matched_withdrawal_ids": matched_ids,
        })

    return 200, {"ok": True, "batch_id": batch_id, "results": results}


def process_bank_return(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    reason = str(payload.get("reason") or "")
    returned_at = str(payload.get("returned_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or returned_at).strip()
    try:
        return_fee = parse_decimal(payload.get("return_fee", "0"), "return_fee")
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_RETURN_FEE", "detail": str(exc)}

    if not return_id or not withdrawal_id or return_fee < ZERO:
        return 400, {"ok": False, "error": "INVALID_RETURN_PAYLOAD"}

    existing = conn.execute("SELECT withdrawal_id, return_fee FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": existing["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": existing["return_fee"],
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if wd is None:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

    ccy = wd["currency"]
    dec = get_currency_decimals(conn, ccy)
    fee_q = quantize_amount(return_fee, dec)

    if wd["status"] == "RETURNED":
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "status": "RETURNED",
            "return_fee": wd["return_fee"],
        }

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED', returned_at = ?, return_fee = ? WHERE withdrawal_id = ?",
        (returned_at, fmt_amount(fee_q, dec), withdrawal_id),
    )
    conn.execute(
        "INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (return_id, withdrawal_id, fmt_amount(fee_q, dec), reason, returned_at, recorded_at),
    )

    entity_id = wd["entity_id"]
    snapshot = resolve_org_snapshot(conn)
    node = snapshot.get(entity_id)
    country = node["country"] if node else "DE"
    m_id = entity_id if (node and node["node_type"] == "MERCHANT") else None
    a_id = entity_id if (node and node["node_type"] == "AGENT") else None
    r_id = None
    if node is None:
        r_info = resolve_rider(conn, entity_id)
        if r_info.get("agent_id"):
            r_id = entity_id
            country = r_info.get("country") or country
        else:
            m_id = entity_id

    period = resolve_open_period(conn, country, returned_at[:7], recorded_at)
    if fee_q > ZERO:
        insert_ledger_entry(
            conn,
            order_id=return_id,
            entry_type="BANK_RETURN_FEE",
            period=period,
            currency=ccy,
            decimals=dec,
            merchant_id=m_id,
            agent_id=a_id,
            rider_id=r_id,
            merchant_delta=-fee_q if m_id else ZERO,
            platform_delta=ZERO,
            agent_delta=-fee_q if a_id else ZERO,
            rider_delta=-fee_q if r_id else ZERO,
            tax_delta=ZERO,
            customer_cash_delta=-fee_q,
            occurred_at=returned_at,
            recorded_at=recorded_at,
            explanation=f"Bank return fee ({reason})",
        )

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_amount(fee_q, dec),
    }
