# -*- coding: utf-8 -*-
"""提现风控拦截、银行回单容差/凑单自动对账与退汇重入账。

- 提现受理：存在未清偿穿仓欠款或超过可用余额一律 409；受理后原币本金进
  pending_withdrawal 冻结。校验与冻结在同一写事务内，高并发不会把可用余额扣穿。
- 银行水单：银行侧实际划扣总额 = paid_amount + bank_fee；指定提现单号时逐单核验，
  未指定时在同主体同打款币种的 PENDING 提现单里按申请时间确定性顺序做子集凑单。
- 乱序补偿：水单先到、提现单后到时先暂存 UNMATCHED，提现单到达后自动重试配平。
- 退汇冲正：本金退回已结算池，按原结算币种扣退汇费并写 BANK_RETURN_FEE 总账分录。
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import fx
import ledger
import org
from errors import bad_request, conflict, not_found
from money import ZERO, fmt, multiply, parse_amount, quantize
from timeutil import period_of

STATUS_PENDING = "PENDING"
STATUS_RECONCILED = "RECONCILED"
STATUS_RETURNED = "RETURNED"
MATCHED = "MATCHED"
MISMATCH = "MISMATCH"
UNMATCHED = "UNMATCHED"
MAX_SUBSET = 20


def _dec(value: Any, field: str = "amount") -> Decimal:
    return parse_amount(value, field, allow_negative=True)


def request_withdrawal(conn, payload: dict, recorded_at: str, decimals_for) -> dict:
    withdrawal_id = (payload.get("withdrawal_id") or "").strip()
    if not withdrawal_id:
        raise bad_request("withdrawal_id 缺失")
    entity_id = (payload.get("entity_id") or "").strip()
    if not entity_id:
        raise bad_request("entity_id 缺失")
    currency = (payload.get("currency") or "").strip().upper()
    if not currency:
        raise bad_request("currency 缺失")
    payout_currency = (payload.get("payout_currency") or "").strip().upper() or currency
    requested_at = payload["_requested_at"]
    decimals = decimals_for(currency)

    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
    ).fetchone()
    if existing is not None:
        return {
            "ok": True, "withdrawal_id": withdrawal_id, "duplicate": True,
            "status": existing["status"],
            "amount": fmt(_dec(existing["amount"]), decimals),
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": fmt(_dec(existing["payout_amount"]), decimals_for(existing["payout_currency"])),
        }

    amount = parse_amount(payload.get("amount"), "amount")
    if amount <= ZERO:
        raise bad_request("提现金额必须大于 0", "INVALID_AMOUNT")

    # 风控拦截：欠款未清或超过可用余额一律当场拒绝
    if ledger.pool_value(conn, entity_id, currency, "DEBT") > ZERO:
        raise conflict("存在未清偿的穿仓欠款，不可提现", "DEBT_OUTSTANDING")
    balance = ledger.account_balance(conn, entity_id, currency, decimals, None)
    available = parse_amount(balance["available_balance"], "available_balance")
    if amount > available:
        raise conflict(
            f"提现金额 {amount} 超过可用余额 {available}", "INSUFFICIENT_AVAILABLE"
        )

    rate = fx.payout_rate(conn, currency, payout_currency, requested_at[:10], recorded_at)
    if rate is None:
        raise conflict(
            f"未配置 {currency}/{payout_currency} 在 {requested_at[:10]} 的牌价", "FX_RATE_NOT_FOUND"
        )
    payout_amount = (
        amount if payout_currency == currency
        else quantize(multiply(amount, rate), decimals_for(payout_currency))
    )

    ledger.post_movement(conn, entity_id, currency, "PENDING_WITHDRAWAL", amount,
                         None, None, requested_at, recorded_at)
    conn.execute(
        """INSERT INTO withdrawals
           (withdrawal_id, entity_id, amount, currency, payout_currency, payout_amount,
            fx_rate, status, requested_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
        (withdrawal_id, entity_id, str(amount), currency, payout_currency,
         str(payout_amount), str(rate), requested_at, recorded_at),
    )
    # 乱序补偿：此前暂存的未匹配水单现在可能配得平了
    _retry_unmatched(conn, entity_id, payout_currency, recorded_at, decimals_for)

    return {
        "ok": True, "withdrawal_id": withdrawal_id, "duplicate": False,
        "status": STATUS_PENDING,
        "amount": fmt(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt(payout_amount, decimals_for(payout_currency)),
    }


def _find_subset(candidates: list[tuple[str, Decimal]], target: Decimal) -> list[str] | None:
    """按申请时间确定性顺序寻找 payout_amount 之和恰好等于 target 的子集。"""
    n = len(candidates)
    if n == 0 or n > MAX_SUBSET:
        return None

    def dfs(index: int, remaining: Decimal, chosen: list[str]) -> list[str] | None:
        if remaining == ZERO:
            return list(chosen)
        if index >= n or remaining < ZERO:
            return None
        withdrawal_id, amount = candidates[index]
        if amount <= remaining:
            chosen.append(withdrawal_id)
            found = dfs(index + 1, remaining - amount, chosen)
            if found is not None:
                return found
            chosen.pop()
        return dfs(index + 1, remaining, chosen)

    return dfs(0, target, [])


def _reconcile(conn, statement, withdrawal_ids: list[str], recorded_at: str) -> None:
    for withdrawal_id in withdrawal_ids:
        row = conn.execute(
            "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
        ).fetchone()
        if row is None or row["status"] != STATUS_PENDING:
            continue
        amount = _dec(row["amount"])
        ledger.post_movement(conn, row["entity_id"], row["currency"], "PENDING_WITHDRAWAL",
                             -amount, None, None, statement["paid_at"], recorded_at)
        ledger.post_movement(conn, row["entity_id"], row["currency"], "WITHDRAWN",
                             amount, None, None, statement["paid_at"], recorded_at)
        conn.execute(
            "UPDATE withdrawals SET status = ?, reconciled_at = ? WHERE withdrawal_id = ?",
            (STATUS_RECONCILED, recorded_at, withdrawal_id),
        )


def _match_statement(conn, statement, recorded_at: str, decimals_for) -> tuple[str, list[str]]:
    entity_id = statement["entity_id"]
    currency = statement["currency"]
    target = _dec(statement["paid_amount"]) + _dec(statement["bank_fee"])
    raw_ids = statement.get("withdrawal_ids")

    if raw_ids:
        ids = [str(i) for i in raw_ids]
        rows = []
        missing = False
        for withdrawal_id in ids:
            row = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
            ).fetchone()
            if row is None:
                missing = True
                break
            rows.append(row)
        if missing:
            return UNMATCHED, []   # 提现单尚未到达：暂存等补偿
        total = sum((_dec(row["payout_amount"]) for row in rows), ZERO)
        if all(row["status"] == STATUS_PENDING for row in rows) and total == target:
            return MATCHED, ids
        return MISMATCH, []

    candidates = [
        (row["withdrawal_id"], _dec(row["payout_amount"]))
        for row in conn.execute(
            """SELECT withdrawal_id, payout_amount FROM withdrawals
               WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
               ORDER BY requested_at ASC, withdrawal_id ASC""",
            (entity_id, currency),
        ).fetchall()
    ]
    found = _find_subset(candidates, target)
    if found:
        return MATCHED, found
    return UNMATCHED, []


def import_statements(conn, payload: dict, recorded_at: str, decimals_for) -> dict:
    batch_id = (payload.get("batch_id") or "").strip()
    if not batch_id:
        raise bad_request("batch_id 缺失")
    atomic = bool(payload.get("atomic"))
    statements = payload.get("statements") or []
    if not isinstance(statements, list):
        raise bad_request("statements 必须是数组")

    results: list[dict] = []
    for raw in statements:
        if not isinstance(raw, dict):
            if atomic:
                raise bad_request("statements 元素必须是对象")
            continue
        bank_txn_id = (raw.get("bank_txn_id") or "").strip()
        if not bank_txn_id:
            if atomic:
                raise bad_request("bank_txn_id 缺失")
            continue
        try:
            paid_amount = parse_amount(raw.get("paid_amount"), "paid_amount")
            bank_fee = parse_amount(raw.get("bank_fee", "0") or "0", "bank_fee")
        except Exception:
            if atomic:
                raise bad_request("水单金额非法")
            continue
        if paid_amount < ZERO or bank_fee < ZERO:
            if atomic:
                raise bad_request("水单金额不能为负", "INVALID_AMOUNT")
            continue

        existing = conn.execute(
            "SELECT * FROM bank_statements WHERE bank_txn_id = ?", (bank_txn_id,)
        ).fetchone()
        if existing is not None:
            results.append({
                "bank_txn_id": bank_txn_id,
                "status": existing["status"],
                "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids"] or "[]"),
            })
            continue

        statement = {
            "bank_txn_id": bank_txn_id,
            "entity_id": (raw.get("entity_id") or "").strip(),
            "currency": (raw.get("currency") or "").strip().upper(),
            "paid_amount": str(paid_amount),
            "bank_fee": str(bank_fee),
            "withdrawal_ids": raw.get("withdrawal_ids"),
            "paid_at": raw["_paid_at"],
        }
        status, matched = _match_statement(conn, statement, recorded_at, decimals_for)
        conn.execute(
            """INSERT INTO bank_statements
               (bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee, status,
                matched_withdrawal_ids, withdrawal_ids, paid_at, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (bank_txn_id, batch_id, statement["entity_id"], statement["currency"],
             statement["paid_amount"], statement["bank_fee"], status,
             json.dumps(matched, ensure_ascii=False),
             json.dumps(statement["withdrawal_ids"], ensure_ascii=False)
             if statement["withdrawal_ids"] is not None else None,
             statement["paid_at"], recorded_at),
        )
        if status == MATCHED and matched:
            _reconcile(conn, statement, matched, recorded_at)
        results.append({"bank_txn_id": bank_txn_id, "status": status,
                        "matched_withdrawal_ids": matched})

    return {"ok": True, "batch_id": batch_id, "results": results}


def _retry_unmatched(conn, entity_id: str, payout_currency: str, recorded_at: str,
                     decimals_for) -> None:
    rows = conn.execute(
        """SELECT * FROM bank_statements
           WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
           ORDER BY paid_at ASC, bank_txn_id ASC""",
        (entity_id, payout_currency),
    ).fetchall()
    for row in rows:
        statement = {
            "bank_txn_id": row["bank_txn_id"],
            "entity_id": row["entity_id"],
            "currency": row["currency"],
            "paid_amount": row["paid_amount"],
            "bank_fee": row["bank_fee"],
            "withdrawal_ids": json.loads(row["withdrawal_ids"]) if row["withdrawal_ids"] else None,
            "paid_at": row["paid_at"],
        }
        status, matched = _match_statement(conn, statement, recorded_at, decimals_for)
        if status != MATCHED or not matched:
            continue
        conn.execute(
            "UPDATE bank_statements SET status = ?, matched_withdrawal_ids = ? WHERE bank_txn_id = ?",
            (MATCHED, json.dumps(matched, ensure_ascii=False), row["bank_txn_id"]),
        )
        _reconcile(conn, statement, matched, recorded_at)


def _entity_columns(conn, entity_id: str) -> dict:
    node = org.resolve_node(conn, entity_id)
    if node is not None and node["node_type"] == "AGENT":
        return {"merchant_id": None, "agent_id": entity_id, "rider_id": None}
    if node is None and org.resolve_rider(conn, entity_id) is not None:
        return {"merchant_id": None, "agent_id": None, "rider_id": entity_id}
    return {"merchant_id": entity_id, "agent_id": None, "rider_id": None}


def bank_return(conn, payload: dict, recorded_at: str, decimals_for) -> dict:
    return_id = (payload.get("return_id") or "").strip()
    if not return_id:
        raise bad_request("return_id 缺失")
    withdrawal_id = (payload.get("withdrawal_id") or "").strip()
    if not withdrawal_id:
        raise bad_request("withdrawal_id 缺失")

    existing = conn.execute(
        "SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)
    ).fetchone()
    if existing is not None:
        row = conn.execute(
            "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
        ).fetchone()
        return {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                "status": row["status"] if row is not None else STATUS_RETURNED,
                "return_fee": fmt(_dec(existing["return_fee"]),
                                  decimals_for(row["currency"]) if row is not None else 2),
                "duplicate": True}

    row = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
    ).fetchone()
    if row is None:
        raise not_found(f"提现单不存在: {withdrawal_id}", "WITHDRAWAL_NOT_FOUND")
    if row["status"] == STATUS_RETURNED:
        return {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                "status": STATUS_RETURNED, "duplicate": True,
                "return_fee": fmt(parse_amount(payload.get("return_fee", "0") or "0", "return_fee"),
                                  decimals_for(row["currency"]))}

    entity_id = row["entity_id"]
    currency = row["currency"]
    decimals = decimals_for(currency)
    amount = _dec(row["amount"])
    return_fee = parse_amount(payload.get("return_fee", "0") or "0", "return_fee")
    returned_at = payload["_returned_at"]

    # 本金退回已结算资金池（无论原单是 PENDING 还是已 RECONCILED）
    if row["status"] == STATUS_PENDING:
        ledger.post_movement(conn, entity_id, currency, "PENDING_WITHDRAWAL", -amount,
                             None, None, returned_at, recorded_at)
    elif row["status"] == STATUS_RECONCILED:
        ledger.post_movement(conn, entity_id, currency, "WITHDRAWN", -amount,
                             None, None, returned_at, recorded_at)
    ledger.post_movement(conn, entity_id, currency, "SETTLED", amount,
                         None, None, returned_at, recorded_at)

    columns = _entity_columns(conn, entity_id)
    entry_id = ledger.post_entry(
        conn,
        order_id=None,
        entry_type="BANK_RETURN_FEE",
        period=period_of(returned_at),
        currency=currency,
        merchant_id=columns["merchant_id"],
        agent_id=columns["agent_id"],
        rider_id=columns["rider_id"],
        merchant_delta=-return_fee if columns["merchant_id"] else ZERO,
        platform_delta=ZERO,
        agent_delta=-return_fee if columns["agent_id"] else ZERO,
        rider_delta=-return_fee if columns["rider_id"] else ZERO,
        tax_delta=ZERO,
        customer_cash_delta=-return_fee,
        occurred_at=returned_at,
        recorded_at=recorded_at,
        explanation=f"Bank return fee ({payload.get('reason') or 'RETURNED'})",
        ref_id=return_id,
    )
    if return_fee > ZERO:
        ledger.apply_charge_delta(conn, entity_id, currency, -return_fee, entry_id,
                                  returned_at, recorded_at)

    conn.execute(
        "UPDATE withdrawals SET status = ? WHERE withdrawal_id = ?",
        (STATUS_RETURNED, withdrawal_id),
    )
    conn.execute(
        """INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason,
           returned_at, recorded_at) VALUES (?, ?, ?, ?, ?, ?)""",
        (return_id, withdrawal_id, str(return_fee), payload.get("reason"),
         returned_at, recorded_at),
    )
    return {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
            "status": STATUS_RETURNED, "return_fee": fmt(return_fee, decimals)}
