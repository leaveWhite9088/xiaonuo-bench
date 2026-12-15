# -*- coding: utf-8 -*-
"""多主体提现风控拦截、银行水单含费/凑单自动对账与退汇冲正入账服务（#32–#34）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import check_stage_fault
from fx_service import lookup_payout_rate
from ledger_service import compute_entity_balance_raw, record_ledger_entry
from money import (
    ConflictError,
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
from org_service import get_org_snapshot, get_rider_profile
from rule_service import get_currency_decimals


def _find_subset_sum(
    candidates: list[tuple[str, Decimal]],
    target: Decimal,
) -> list[str] | None:
    """在按申请时间有序排列的待核销提现单中，确定性寻找总和严格等于 target 的最早子集。"""
    n = len(candidates)
    if target <= ZERO or n == 0:
        return None

    # 后缀和剪枝，避免大规模候选集无谓回溯
    suffix_sums = [ZERO] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sums[i] = suffix_sums[i + 1] + candidates[i][1]

    if suffix_sums[0] < target:
        return None

    chosen: list[str] = []

    def dfs(idx: int, rem: Decimal) -> bool:
        if rem == ZERO:
            return True
        if idx >= n or rem < ZERO or suffix_sums[idx] < rem:
            return False
        wid, amt = candidates[idx]
        if amt <= rem:
            chosen.append(wid)
            if dfs(idx + 1, rem - amt):
                return True
            chosen.pop()
        return dfs(idx + 1, rem)

    if dfs(0, target):
        return chosen
    return None


def _try_match_statement(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    currency: str,
    bank_total: Decimal,
    req_wids: list[str],
    recorded_at_ts: str,
) -> tuple[str, list[str]]:
    """尝试对单条银行水单执行核销（支持显式提现单号核销、乱序暂存 UNMATCHED 与自动凑单）。"""
    if req_wids:
        placeholders = ",".join("?" for _ in req_wids)
        rows = conn.execute(
            f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders})",
            req_wids,
        ).fetchall()
        row_map = {r["withdrawal_id"]: r for r in rows}

        # 若存在尚未到达系统的提现单号，先暂存为 UNMATCHED 待后续提现到达后自动触发对账
        if len(row_map) < len(set(req_wids)):
            return "UNMATCHED", []

        # 检查全部提现单均处于 PENDING 且打款币种一致
        total_payout = ZERO
        for wid in req_wids:
            w = row_map[wid]
            if w["status"] != "PENDING" or w["payout_currency"] != currency:
                return "MISMATCH", []
            total_payout += Decimal(w["payout_amount"])

        if total_payout != bank_total:
            return "MISMATCH", []

        for wid in req_wids:
            conn.execute(
                """
                UPDATE withdrawals
                SET status = 'RECONCILED', reconciled_recorded_at = ?
                WHERE withdrawal_id = ?
                """,
                (recorded_at_ts, wid),
            )
        return "MATCHED", list(req_wids)

    # 未传 withdrawal_ids：在同主体、同打款币种的所有 PENDING 提现单中按申请时间顺序自动凑单
    pend_rows = conn.execute(
        """
        SELECT withdrawal_id, payout_amount FROM withdrawals
        WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
        ORDER BY requested_at ASC, withdrawal_id ASC
        """,
        (entity_id, currency),
    ).fetchall()
    candidates = [(r["withdrawal_id"], Decimal(r["payout_amount"])) for r in pend_rows]
    matched = _find_subset_sum(candidates, bank_total)
    if not matched:
        return "UNMATCHED", []

    for wid in matched:
        conn.execute(
            """
            UPDATE withdrawals
            SET status = 'RECONCILED', reconciled_recorded_at = ?
            WHERE withdrawal_id = ?
            """,
            (recorded_at_ts, wid),
        )
    return "MATCHED", matched


def _drain_unmatched_statements(
    conn: sqlite3.Connection,
    entity_id: str,
    payout_currency: str,
    recorded_at_ts: str,
) -> None:
    """新提现单落盘后，自动扫描并尝试匹配此前乱序先到或尚未凑齐的 UNMATCHED 银行水单。"""
    rows = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
        ORDER BY seq ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()

    for s in rows:
        req_wids = json.loads(s["requested_withdrawal_ids_json"] or "[]")
        bank_total = Decimal(s["paid_amount"]) + Decimal(s["bank_fee"])
        new_status, matched_ids = _try_match_statement(
            conn,
            entity_id=entity_id,
            currency=payout_currency,
            bank_total=bank_total,
            req_wids=req_wids,
            recorded_at_ts=max(s["recorded_at"], recorded_at_ts),
        )
        if new_status != "UNMATCHED":
            conn.execute(
                """
                UPDATE bank_statements
                SET status = ?, matched_withdrawal_ids_json = ?
                WHERE bank_txn_id = ?
                """,
                (new_status, json.dumps(matched_ids, ensure_ascii=False), s["bank_txn_id"]),
            )


def request_withdrawal(conn: sqlite3.Connection, payload: dict) -> dict:
    """#32 发起账户资金提现申请（欠款拦截 + 可用余额防超扣 + 跨币种点差换汇 + 乱序水单补偿）。"""
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    amount = to_decimal(payload.get("amount"), "amount")
    currency = str(payload.get("currency") or "").strip().upper()
    payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
    requested_at_raw = str(payload.get("requested_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or requested_at_raw).strip()

    if not withdrawal_id or not entity_id or not currency or not requested_at_raw:
        raise ValidationError("Missing required withdrawal fields")
    if amount <= ZERO:
        raise ValidationError("Withdrawal amount must be positive")

    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "withdrawal_id": existing["withdrawal_id"],
            "duplicate": True,
            "status": existing["status"],
            "amount": existing["amount"],
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": existing["payout_amount"],
        }

    decimals = get_currency_decimals(conn, currency)
    payout_decimals = get_currency_decimals(conn, payout_currency)
    amount_q = quantize_amount(amount, decimals)

    # 在 BEGIN IMMEDIATE 写锁内校验欠款与可用余额，严禁高并发扣穿
    pools = compute_entity_balance_raw(conn, entity_id, currency)
    if pools["debt_balance"] > ZERO:
        raise ConflictError("DEBT_BALANCE_EXISTS")
    if amount_q > pools["available_balance"]:
        raise ConflictError("INSUFFICIENT_AVAILABLE_BALANCE")

    if payout_currency == currency:
        eff_rate = ONE
        payout_amount_q = amount_q
    else:
        eff_rate = lookup_payout_rate(conn, currency, payout_currency, requested_at_raw[:10])
        payout_amount_q = quantize_amount(amount_q * eff_rate, payout_decimals)

    req_ts = to_sortable_ts(requested_at_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, payout_currency,
            payout_amount, fx_rate_used, status,
            requested_at, requested_at_raw, recorded_at, recorded_at_raw
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            fmt_amount(amount_q, decimals),
            currency,
            payout_currency,
            fmt_amount(payout_amount_q, payout_decimals),
            fmt_rate(eff_rate, 4),
            req_ts,
            requested_at_raw,
            rec_ts,
            recorded_at_raw,
        ),
    )

    check_stage_fault("FAIL_MID_WITHDRAWAL")

    # 若有早于提现单到达的 UNMATCHED 银行水单，立即自动触发补偿核销
    _drain_unmatched_statements(conn, entity_id, payout_currency, rec_ts)

    final_row = conn.execute(
        "SELECT status FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()

    return {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": final_row["status"] if final_row else "PENDING",
        "amount": fmt_amount(amount_q, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_amount(payout_amount_q, payout_decimals),
    }


def import_bank_statements(conn: sqlite3.Connection, payload: dict) -> dict:
    """#33 批量导入银行回单核销对账（支持含费对账、乱序暂存、子集凑单与 atomic 整批回滚）。"""
    batch_id = str(payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    recorded_at_raw = str(payload.get("recorded_at") or "").strip()
    statements = payload.get("statements")

    if not batch_id or not recorded_at_raw or not isinstance(statements, list):
        raise ValidationError("Missing required bank-statements batch fields")

    existing = conn.execute(
        "SELECT batch_id, results_json FROM bank_statement_batches WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "batch_id": existing["batch_id"],
            "results": json.loads(existing["results_json"] or "[]"),
        }

    rec_ts = to_sortable_ts(recorded_at_raw)
    results: list[dict] = []

    for stmt in statements:
        if not isinstance(stmt, dict):
            if atomic:
                raise ValidationError("Statement item must be an object")
            continue

        bank_txn_id = str(stmt.get("bank_txn_id") or "").strip()
        entity_id = str(stmt.get("entity_id") or "").strip()
        currency = str(stmt.get("currency") or "").strip().upper()
        paid_at_raw = str(stmt.get("paid_at") or recorded_at_raw).strip()

        try:
            paid_amount = to_decimal(stmt.get("paid_amount"), "paid_amount")
            bank_fee = to_optional_decimal(stmt.get("bank_fee"), "bank_fee", ZERO)
            if not bank_txn_id or not entity_id or not currency:
                raise ValidationError("Missing required statement fields")
            if paid_amount < ZERO or bank_fee < ZERO:
                raise ValidationError("paid_amount and bank_fee cannot be negative")
            paid_at_ts = to_sortable_ts(paid_at_raw)
        except ValidationError:
            if atomic:
                raise
            results.append({"bank_txn_id": bank_txn_id, "status": "MISMATCH", "matched_withdrawal_ids": []})
            continue

        # 单条水单幂等防重
        dup = conn.execute(
            "SELECT bank_txn_id, status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
            (bank_txn_id,),
        ).fetchone()
        if dup:
            results.append(
                {
                    "bank_txn_id": dup["bank_txn_id"],
                    "status": dup["status"],
                    "matched_withdrawal_ids": json.loads(dup["matched_withdrawal_ids_json"] or "[]"),
                }
            )
            continue

        decimals = get_currency_decimals(conn, currency)
        paid_q = quantize_amount(paid_amount, decimals)
        fee_q = quantize_amount(bank_fee, decimals)
        bank_total = paid_q + fee_q

        raw_wids = stmt.get("withdrawal_ids")
        req_wids = [str(w).strip() for w in (raw_wids or []) if str(w).strip()]

        status, matched_ids = _try_match_statement(
            conn,
            entity_id=entity_id,
            currency=currency,
            bank_total=bank_total,
            req_wids=req_wids,
            recorded_at_ts=rec_ts,
        )

        conn.execute(
            """
            INSERT INTO bank_statements (
                bank_txn_id, batch_id, entity_id, currency,
                paid_amount, bank_fee, paid_at, paid_at_raw,
                requested_withdrawal_ids_json, matched_withdrawal_ids_json,
                status, recorded_at, recorded_at_raw
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bank_txn_id,
                batch_id,
                entity_id,
                currency,
                fmt_amount(paid_q, decimals),
                fmt_amount(fee_q, decimals),
                paid_at_ts,
                paid_at_raw,
                json.dumps(req_wids, ensure_ascii=False),
                json.dumps(matched_ids, ensure_ascii=False),
                status,
                rec_ts,
                recorded_at_raw,
            ),
        )
        results.append(
            {
                "bank_txn_id": bank_txn_id,
                "status": status,
                "matched_withdrawal_ids": matched_ids,
            }
        )

    check_stage_fault("FAIL_MID_RECONCILIATION")

    conn.execute(
        "INSERT INTO bank_statement_batches (batch_id, recorded_at, results_json) VALUES (?, ?, ?)",
        (batch_id, rec_ts, json.dumps(results, ensure_ascii=False)),
    )
    return {"ok": True, "batch_id": batch_id, "results": results}


def process_bank_return(conn: sqlite3.Connection, payload: dict) -> dict:
    """#34 银行退汇冲正与退票费入账：退回原币提现本金并写入 BANK_RETURN_FEE 总账分录。"""
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    return_fee = to_optional_decimal(payload.get("return_fee"), "return_fee", ZERO)
    reason = str(payload.get("reason") or "")
    returned_at_raw = str(payload.get("returned_at") or "").strip()
    recorded_at_raw = str(payload.get("recorded_at") or returned_at_raw).strip()

    if not return_id or not withdrawal_id or not returned_at_raw:
        raise ValidationError("Missing required bank-return fields")
    if return_fee < ZERO:
        raise ValidationError("return_fee cannot be negative")

    existing = conn.execute(
        "SELECT return_id, withdrawal_id, return_fee FROM bank_returns WHERE return_id = ?",
        (return_id,),
    ).fetchone()
    if existing:
        return {
            "ok": True,
            "return_id": existing["return_id"],
            "withdrawal_id": existing["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": existing["return_fee"],
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if not wd:
        raise NotFoundError(f"Withdrawal not found: {withdrawal_id}")

    currency = wd["currency"]
    entity_id = wd["entity_id"]
    decimals = get_currency_decimals(conn, currency)
    fee_q = quantize_amount(return_fee, decimals)

    ret_ts = to_sortable_ts(returned_at_raw)
    rec_ts = to_sortable_ts(recorded_at_raw)

    conn.execute(
        """
        UPDATE withdrawals
        SET status = 'RETURNED', returned_recorded_at = ?
        WHERE withdrawal_id = ?
        """,
        (rec_ts, withdrawal_id),
    )

    conn.execute(
        """
        INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (return_id, withdrawal_id, fmt_amount(fee_q, decimals), reason, ret_ts, rec_ts),
    )

    check_stage_fault("FAIL_MID_BANK_RETURN")

    if fee_q > ZERO:
        snap = get_org_snapshot(conn)
        node = snap.get(entity_id)
        m_delta = ZERO
        p_delta = ZERO
        a_delta = ZERO
        r_delta = ZERO
        merchant_id = ""
        agent_id = ""
        rider_id = None
        country = None

        if node and node["node_type"] == "MERCHANT":
            merchant_id = entity_id
            agent_id = node.get("parent_id") or "HQ"
            country = node.get("country")
            m_delta = -fee_q
        elif node and node["node_type"] == "AGENT":
            merchant_id = entity_id
            agent_id = entity_id
            country = node.get("country")
            a_delta = -fee_q
        elif entity_id in ("PLATFORM", "HQ") or (node and node["node_type"] == "HQ"):
            merchant_id = "HQ"
            agent_id = "HQ"
            p_delta = -fee_q
        else:
            prof = get_rider_profile(conn, entity_id)
            rider_id = entity_id
            agent_id = prof.get("agent_id") or "HQ"
            merchant_id = agent_id
            country = prof.get("country")
            r_delta = -fee_q

        if not country:
            c_row = conn.execute(
                "SELECT country FROM country_rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
                (currency,),
            ).fetchone()
            country = c_row["country"] if c_row else None

        record_ledger_entry(
            conn,
            entry_id=f"LE_BRET_{return_id}",
            order_id=f"BRET_{withdrawal_id}",
            entry_type="BANK_RETURN_FEE",
            period=extract_period(returned_at_raw),
            currency=currency,
            decimals=decimals,
            merchant_id=merchant_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=m_delta,
            platform_delta=p_delta,
            agent_delta=a_delta,
            rider_delta=r_delta,
            tax_delta=ZERO,
            customer_cash_delta=-fee_q,
            occurred_at_raw=returned_at_raw,
            recorded_at_raw=recorded_at_raw,
            explanation=f"Bank return fee ({reason})",
            is_released_direct=1,
            country=country,
        )

    return {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_amount(fee_q, decimals),
    }
