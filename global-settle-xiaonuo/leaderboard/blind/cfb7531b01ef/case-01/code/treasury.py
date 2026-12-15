# -*- coding: utf-8 -*-
"""司库提现风控拦截、银行水单含费核销（支持确定性子集凑单与乱序自动补配）及退汇冲正模块（#32–#34）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault
from fx import compute_payout_conversion
from ledger import (
    compute_available,
    ensure_balance_row,
    post_settled_delta,
    post_withdrawal_pool_delta,
    record_ledger_entry,
)
from money import ZERO, fmt_money, fmt_rate, month_period, norm_ts, quantize, to_decimal
from orgs import load_org_snapshot, resolve_rider
from rules import get_currency_decimals


def _infer_entity_country_and_role(conn: sqlite3.Connection, entity_id: str, currency: str) -> tuple[str | None, str]:
    snap = load_org_snapshot(conn)
    node = snap.get(entity_id)
    if node is not None:
        return node["country"], node["node_type"]
    r = resolve_rider(conn, entity_id)
    if r["country"] is not None or r["agent_id"] is not None:
        return r["country"], "RIDER"
    row = conn.execute(
        "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
        (currency.upper(),),
    ).fetchone()
    return (row["country"] if row is not None else None), "MERCHANT"


def _subset_sum_match(candidates: list[tuple[str, int]], target: int) -> list[str] | None:
    """确定性子集和搜索（按申请时间升序优先匹配最早组合），带后缀和剪枝防指数爆炸。"""
    if target <= 0 or not candidates:
        return None
    # 快速单笔直配
    for wid, val in candidates:
        if val == target:
            return [wid]

    n = len(candidates)
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + candidates[i][1]
    if suffix[0] < target:
        return None

    chosen: list[str] = []
    steps = [0]
    MAX_STEPS = 200_000

    def _dfs(idx: int, rem: int) -> bool:
        if rem == 0:
            return True
        if idx >= n or rem < 0 or suffix[idx] < rem:
            return False
        steps[0] += 1
        if steps[0] > MAX_STEPS:
            return False
        wid, val = candidates[idx]
        if val <= rem:
            chosen.append(wid)
            if _dfs(idx + 1, rem - val):
                return True
            chosen.pop()
        return _dfs(idx + 1, rem)

    if _dfs(0, target):
        return list(chosen)
    return None


def _reconcile_withdrawals(
    conn: sqlite3.Connection,
    w_rows: list[sqlite3.Row],
    *,
    bank_txn_id: str,
    recorded_at: str,
) -> None:
    for w in w_rows:
        amt = Decimal(w["amount"])
        dec = int(w["currency_decimals"])
        post_withdrawal_pool_delta(
            conn,
            w["entity_id"],
            w["currency"],
            pending_wd_delta=-amt,
            withdrawn_delta=amt,
            decimals=dec,
            ref_id=bank_txn_id,
            recorded_at=recorded_at,
        )
        conn.execute(
            """
            UPDATE withdrawals
            SET status = 'RECONCILED', bank_txn_id = ?, reconciled_at = ?
            WHERE withdrawal_id = ?
            """,
            (bank_txn_id, recorded_at, w["withdrawal_id"]),
        )


def _match_single_statement(
    conn: sqlite3.Connection,
    *,
    bank_txn_id: str,
    entity_id: str,
    currency: str,
    decimals: int,
    paid_amount: Decimal,
    bank_fee: Decimal,
    requested_wids: list[str],
    recorded_at: str,
) -> tuple[str, list[str]]:
    target_gross = quantize(paid_amount + bank_fee, decimals)
    if requested_wids:
        placeholders = ",".join("?" for _ in requested_wids)
        rows = conn.execute(
            f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders})",
            requested_wids,
        ).fetchall()
        by_id = {r["withdrawal_id"]: r for r in rows}
        # 若存在尚未到达的提现单号，暂存为 UNMATCHED 等后续提现到达自动补配
        if any(wid not in by_id for wid in requested_wids):
            return "UNMATCHED", []
        ordered_rows = [by_id[wid] for wid in requested_wids]
        if any(
            r["status"] != "PENDING" or r["payout_currency"] != currency or r["entity_id"] != entity_id
            for r in ordered_rows
        ):
            return "MISMATCH", []
        total_payout = sum((Decimal(r["payout_amount"]) for r in ordered_rows), ZERO)
        if total_payout == target_gross:
            _reconcile_withdrawals(conn, ordered_rows, bank_txn_id=bank_txn_id, recorded_at=recorded_at)
            return "MATCHED", list(requested_wids)
        return "MISMATCH", []

    # 未指定 withdrawal_ids：在同主体、同打款币种的所有 PENDING 提现单中自动凑单核销
    pending_rows = conn.execute(
        """
        SELECT * FROM withdrawals
        WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
        ORDER BY requested_at ASC, withdrawal_id ASC
        """,
        (entity_id, currency),
    ).fetchall()
    if not pending_rows:
        return "UNMATCHED", []

    scale = Decimal(10) ** decimals
    target_int = int(target_gross * scale)
    candidates = [(r["withdrawal_id"], int(Decimal(r["payout_amount"]) * scale)) for r in pending_rows]
    matched_ids = _subset_sum_match(candidates, target_int)
    if matched_ids is None:
        return "UNMATCHED", []

    by_id = {r["withdrawal_id"]: r for r in pending_rows}
    matched_rows = [by_id[wid] for wid in matched_ids]
    _reconcile_withdrawals(conn, matched_rows, bank_txn_id=bank_txn_id, recorded_at=recorded_at)
    return "MATCHED", matched_ids


def try_reconcile_unmatched_statements(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    payout_currency: str,
    recorded_at: str,
) -> None:
    """新提现单到达时，自动重扫该主体同币种 UNMATCHED 银行回单池并触发乱序补配。"""
    stmts = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE status = 'UNMATCHED' AND entity_id = ? AND currency = ?
        ORDER BY id ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()
    for st in stmts:
        req_wids = json.loads(st["requested_withdrawal_ids_json"] or "[]")
        new_status, matched_ids = _match_single_statement(
            conn,
            bank_txn_id=st["bank_txn_id"],
            entity_id=st["entity_id"],
            currency=st["currency"],
            decimals=int(st["currency_decimals"]),
            paid_amount=Decimal(st["paid_amount"]),
            bank_fee=Decimal(st["bank_fee"]),
            requested_wids=req_wids,
            recorded_at=recorded_at,
        )
        if new_status != "UNMATCHED":
            conn.execute(
                """
                UPDATE bank_statements
                SET status = ?, matched_withdrawal_ids_json = ?, matched_at = ?
                WHERE bank_txn_id = ?
                """,
                (
                    new_status,
                    json.dumps(matched_ids, ensure_ascii=False),
                    recorded_at if new_status == "MATCHED" else None,
                    st["bank_txn_id"],
                ),
            )


def request_withdrawal(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#32 发起账户资金提现申请（欠款拦截、高并发防超提、跨境换汇点差与乱序水单自动补配）。"""
    withdrawal_id = (payload.get("withdrawal_id") or "").strip()
    entity_id = (payload.get("entity_id") or "").strip()
    currency = (payload.get("currency") or "").strip().upper()
    payout_currency = (payload.get("payout_currency") or currency).strip().upper()
    if not withdrawal_id or not entity_id or not currency:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}

    existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "withdrawal_id": existing["withdrawal_id"],
            "duplicate": True,
            "status": existing["status"],
            "amount": fmt_money(existing["amount"], int(existing["currency_decimals"])),
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": fmt_money(existing["payout_amount"], int(existing["payout_decimals"])),
        }

    decimals = get_currency_decimals(conn, currency)
    try:
        amount = to_decimal(payload.get("amount"), field_name="amount")
        assert amount is not None and amount > ZERO
        amount = quantize(amount, decimals)
        requested_at = norm_ts(payload.get("requested_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("requested_at"))
        assert requested_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_VALUES", "detail": str(exc)}

    # 校验欠款与可用余额（外层事务已持写锁，彻底杜绝高并发超提）
    bals = ensure_balance_row(conn, entity_id, currency)
    if bals["DEBT"] > ZERO:
        return 409, {
            "ok": False,
            "error": "OUTSTANDING_DEBT",
            "debt_balance": fmt_money(bals["DEBT"], decimals),
        }
    avail = compute_available(bals)
    if amount > avail:
        return 409, {
            "ok": False,
            "error": "INSUFFICIENT_AVAILABLE_BALANCE",
            "available_balance": fmt_money(avail, decimals),
        }

    payout_amount, eff_rate, spread_bps, p_dec = compute_payout_conversion(
        conn,
        amount=amount,
        currency=currency,
        payout_currency=payout_currency,
        date=requested_at[:10],
        as_of=recorded_at,
    )
    if payout_amount is None or eff_rate is None:
        return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND", "base": currency, "quote": payout_currency}

    country, _ = _infer_entity_country_and_role(conn, entity_id, currency)

    # 冻结提现本金到 pending_withdrawal
    post_withdrawal_pool_delta(
        conn,
        entity_id,
        currency,
        pending_wd_delta=amount,
        decimals=decimals,
        ref_id=withdrawal_id,
        recorded_at=recorded_at,
    )
    check_stage_fault("FAIL_MID_WITHDRAWAL")

    conn.execute(
        """
        INSERT INTO withdrawals(
            withdrawal_id, entity_id, country, amount, currency, currency_decimals,
            payout_currency, payout_decimals, payout_amount, fx_rate_used, spread_bps,
            status, requested_at, recorded_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            country,
            fmt_money(amount, decimals),
            currency,
            decimals,
            payout_currency,
            p_dec,
            fmt_money(payout_amount, p_dec),
            fmt_rate(eff_rate),
            spread_bps,
            requested_at,
            recorded_at,
        ),
    )

    # 尝试自动配平此前乱序先到的 UNMATCHED 银行回单
    try_reconcile_unmatched_statements(
        conn, entity_id=entity_id, payout_currency=payout_currency, recorded_at=recorded_at
    )

    final_row = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": final_row["status"] if final_row is not None else "PENDING",
        "amount": fmt_money(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_money(payout_amount, p_dec),
    }


def reconcile_bank_statements(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#33 批量导入银行回单核销对账（支持 atomic 整批回滚、含费核销、子集凑单与乱序暂存）。"""
    batch_id = (payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    statements = payload.get("statements")
    if not batch_id or not isinstance(statements, list):
        return 400, {"ok": False, "error": "INVALID_BATCH_PAYLOAD"}

    existing = conn.execute(
        "SELECT batch_id, results_json FROM bank_statement_batches WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "batch_id": existing["batch_id"],
            "results": json.loads(existing["results_json"] or "[]"),
        }

    try:
        recorded_at = norm_ts(payload.get("recorded_at"))
        assert recorded_at is not None
    except (ValueError, AssertionError) as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

    # 先对整批做严格校验（atomic=True 时任一非法明细直接 400 且零写入）
    parsed_stmts: list[dict[str, Any]] = []
    for idx, s in enumerate(statements):
        if not isinstance(s, dict):
            return 400, {"ok": False, "error": "INVALID_STATEMENT_ITEM", "index": idx}
        btx = (s.get("bank_txn_id") or "").strip()
        eid = (s.get("entity_id") or "").strip()
        ccy = (s.get("currency") or "").strip().upper()
        if not btx or not eid or not ccy:
            return 400, {"ok": False, "error": "MISSING_STATEMENT_FIELDS", "index": idx}
        dec = get_currency_decimals(conn, ccy)
        try:
            paid = to_decimal(s.get("paid_amount"), field_name="paid_amount")
            fee = to_decimal(s.get("bank_fee", "0"), field_name="bank_fee")
            assert paid is not None and fee is not None
            if paid < ZERO or fee < ZERO or (paid + fee) <= ZERO:
                raise ValueError("paid_amount and bank_fee must be non-negative and total > 0")
            paid_at = norm_ts(s.get("paid_at") or recorded_at)
            assert paid_at is not None
            wids_raw = s.get("withdrawal_ids") or []
            if not isinstance(wids_raw, list):
                raise ValueError("withdrawal_ids must be a list or null")
            wids = [str(w).strip() for w in wids_raw if str(w).strip()]
        except (ValueError, AssertionError, TypeError) as exc:
            if atomic:
                return 400, {"ok": False, "error": "INVALID_STATEMENT_VALUES", "index": idx, "detail": str(exc)}
            continue

        parsed_stmts.append({
            "bank_txn_id": btx,
            "entity_id": eid,
            "currency": ccy,
            "decimals": dec,
            "paid_amount": quantize(paid, dec),
            "bank_fee": quantize(fee, dec),
            "paid_at": paid_at,
            "withdrawal_ids": wids,
        })

    results: list[dict[str, Any]] = []
    for idx, ps in enumerate(parsed_stmts):
        if idx > 0:
            check_stage_fault("FAIL_MID_RECONCILE")
        ex_st = conn.execute(
            "SELECT bank_txn_id, status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
            (ps["bank_txn_id"],),
        ).fetchone()
        if ex_st is not None:
            results.append({
                "bank_txn_id": ex_st["bank_txn_id"],
                "status": ex_st["status"],
                "matched_withdrawal_ids": json.loads(ex_st["matched_withdrawal_ids_json"] or "[]"),
            })
            continue

        status, matched_ids = _match_single_statement(
            conn,
            bank_txn_id=ps["bank_txn_id"],
            entity_id=ps["entity_id"],
            currency=ps["currency"],
            decimals=ps["decimals"],
            paid_amount=ps["paid_amount"],
            bank_fee=ps["bank_fee"],
            requested_wids=ps["withdrawal_ids"],
            recorded_at=recorded_at,
        )
        conn.execute(
            """
            INSERT INTO bank_statements(
                bank_txn_id, batch_id, entity_id, currency, currency_decimals,
                paid_amount, bank_fee, paid_at,
                requested_withdrawal_ids_json, matched_withdrawal_ids_json,
                status, recorded_at, matched_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ps["bank_txn_id"],
                batch_id,
                ps["entity_id"],
                ps["currency"],
                ps["decimals"],
                fmt_money(ps["paid_amount"], ps["decimals"]),
                fmt_money(ps["bank_fee"], ps["decimals"]),
                ps["paid_at"],
                json.dumps(ps["withdrawal_ids"], ensure_ascii=False),
                json.dumps(matched_ids, ensure_ascii=False),
                status,
                recorded_at,
                recorded_at if status == "MATCHED" else None,
            ),
        )
        results.append({
            "bank_txn_id": ps["bank_txn_id"],
            "status": status,
            "matched_withdrawal_ids": matched_ids,
        })

    check_stage_fault("FAIL_MID_RECONCILE")
    conn.execute(
        "INSERT INTO bank_statement_batches(batch_id, atomic, recorded_at, results_json) VALUES (?, ?, ?, ?)",
        (batch_id, 1 if atomic else 0, recorded_at, json.dumps(results, ensure_ascii=False)),
    )
    return 200, {"ok": True, "batch_id": batch_id, "results": results}


def process_bank_return(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """#34 银行退汇冲正与退票费入账（退回本金 + 记入 BANK_RETURN_FEE 总账分录，不足记 debt_balance）。"""
    return_id = (payload.get("return_id") or "").strip()
    withdrawal_id = (payload.get("withdrawal_id") or "").strip()
    if not return_id or not withdrawal_id:
        return 400, {"ok": False, "error": "INVALID_BANK_RETURN_PAYLOAD"}

    existing = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing is not None:
        dec = get_currency_decimals(conn, existing["currency"])
        return 200, {
            "ok": True,
            "return_id": existing["return_id"],
            "withdrawal_id": existing["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": fmt_money(existing["return_fee"], dec),
        }

    w_row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if w_row is None:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

    ccy = w_row["currency"]
    dec = int(w_row["currency_decimals"])
    z = quantize(ZERO, dec)

    try:
        return_fee = quantize(to_decimal(payload.get("return_fee", "0"), field_name="return_fee") or ZERO, dec)
        if return_fee < ZERO:
            raise ValueError("return_fee cannot be negative")
        returned_at = norm_ts(payload.get("returned_at"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("returned_at"))
        assert returned_at is not None and recorded_at is not None
    except (ValueError, AssertionError, TypeError) as exc:
        return 400, {"ok": False, "error": "INVALID_BANK_RETURN_VALUES", "detail": str(exc)}

    if w_row["status"] == "RETURNED":
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "status": "RETURNED",
            "return_fee": fmt_money(return_fee, dec),
        }

    amt = Decimal(w_row["amount"])
    entity_id = w_row["entity_id"]
    country, role = _infer_entity_country_and_role(conn, entity_id, ccy)
    country = w_row["country"] or country

    # 1. 退回原提现本金（无论原提现单处于 PENDING 还是已 RECONCILED）
    if w_row["status"] == "PENDING":
        post_withdrawal_pool_delta(
            conn, entity_id, ccy, pending_wd_delta=-amt, decimals=dec, ref_id=return_id, recorded_at=recorded_at
        )
    elif w_row["status"] == "RECONCILED":
        post_withdrawal_pool_delta(
            conn, entity_id, ccy, withdrawn_delta=-amt, decimals=dec, ref_id=return_id, recorded_at=recorded_at
        )

    # 2. 写入 BANK_RETURN_FEE 总账分录（五方之和 == customer_cash_delta == -return_fee）
    m_id = a_id = r_id = None
    m_delta = a_delta = r_delta = z
    if role == "AGENT":
        a_id = entity_id
        a_delta = -return_fee
    elif role == "RIDER":
        r_id = entity_id
        r_delta = -return_fee
    else:
        m_id = entity_id
        m_delta = -return_fee

    entry_id = record_ledger_entry(
        conn,
        order_id=None,
        entry_type="BANK_RETURN_FEE",
        period=month_period(returned_at),
        currency=ccy,
        decimals=dec,
        merchant_id=m_id,
        agent_id=a_id,
        rider_id=r_id,
        country=country,
        merchant_delta=m_delta,
        platform_delta=z,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=z,
        customer_cash_delta=-return_fee,
        occurred_at=returned_at,
        recorded_at=recorded_at,
        explanation=f"Bank return fee {return_id} for {withdrawal_id}: {payload.get('reason') or ''}",
    )

    check_stage_fault("FAIL_MID_BANK_RETURN")

    # 3. 扣除退汇手续费（本金退回后若仍不足抵扣欠款与退汇费，差额自动计入 debt_balance）
    if return_fee > ZERO:
        post_settled_delta(
            conn, entity_id, ccy, -return_fee, dec,
            order_id=None, ref_id=entry_id, recorded_at=recorded_at,
        )

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED', return_id = ?, returned_at = ? WHERE withdrawal_id = ?",
        (return_id, returned_at, withdrawal_id),
    )
    conn.execute(
        """
        INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, currency, reason, returned_at, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            return_id,
            withdrawal_id,
            fmt_money(return_fee, dec),
            ccy,
            str(payload.get("reason") or ""),
            returned_at,
            recorded_at,
        ),
    )
    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_money(return_fee, dec),
    }
