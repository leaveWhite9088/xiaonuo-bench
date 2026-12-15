# -*- coding: utf-8 -*-
"""多主体提现、跨境换汇点差、银行回单自动对账与退汇冲正（#32–#34）。

**提现风控**：主体在该结算币种下存在未清偿穿仓欠款（``debt_balance > 0``），
或申请金额超过当前 ``available_balance``，一律当场拦截（409）。受理后原币本金
从已入账池转入 ``pending_withdrawal`` 冻结。由于写接口整体包在
``BEGIN IMMEDIATE`` 事务中，并发提现会被写写互斥串行化，**不可能把可用余额
扣穿成负数**。

**银行回单**：银行实际划扣总额 = ``paid_amount + bank_fee``。回单显式指定提现单号
时逐单核验；未指定时在同主体同打款币种的待核销提现中做**确定性子集凑单**
（按申请时间排序），命中即核销，未命中暂存 ``UNMATCHED`` 等后续提现到达再试。

**退汇冲正**：本金退回已结算资金池，并写入 ``BANK_RETURN_FEE`` 总账分录
（主体 ``-fee``、外部现金流 ``-fee``，五方之和等于现金变动）。
"""
from __future__ import annotations

import json
import sqlite3

import fx
import ledger
import rules
import timeutil
from money import ZERO, fmt, quantize, to_decimal

STATUS_PENDING = "PENDING"
STATUS_RECONCILED = "RECONCILED"
STATUS_RETURNED = "RETURNED"

MATCHED = "MATCHED"
MISMATCH = "MISMATCH"
UNMATCHED = "UNMATCHED"


class WithdrawalError(Exception):
    """提现 / 对账相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


# ------------------------------------------------------------ 提现申请 --------
def request_withdrawal(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#32 发起账户资金提现申请。"""
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    if not withdrawal_id:
        raise WithdrawalError(400, "INVALID_REQUEST", "withdrawal_id 不能为空")
    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)
    ).fetchone()
    if existing is not None:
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
    entity_id = str(payload.get("entity_id") or "").strip()
    if not entity_id:
        raise WithdrawalError(400, "INVALID_REQUEST", "entity_id 不能为空")
    currency = str(payload.get("currency") or "").strip().upper()
    if not currency:
        raise WithdrawalError(400, "INVALID_REQUEST", "currency 不能为空")
    amount = to_decimal(payload.get("amount", "0"), "amount")
    if amount <= ZERO:
        raise WithdrawalError(400, "INVALID_AMOUNT", "提现金额必须大于 0")
    payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
    requested_at = payload.get("requested_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    requested_ts = timeutil.sort_key(requested_at, "requested_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    decimals = rules.decimals_for_currency(conn, currency)
    role = ledger.entity_role(conn, entity_id)
    if role in (ledger.ROLE_NONE, ledger.ROLE_STORE):
        raise WithdrawalError(404, "ENTITY_NOT_FOUND", f"提现主体不存在: {entity_id}")

    # 风控：有未清偿穿仓欠款 -> 拦截
    debt = ledger.bucket_amount(conn, entity_id, currency, ledger.BUCKET_DEBT, decimals)
    if debt > ZERO:
        raise WithdrawalError(409, "OUTSTANDING_DEBT", f"主体尚有未清偿欠款 {fmt(debt, decimals)}")

    balances = ledger.account_balance(conn, entity_id, currency, decimals)
    available = to_decimal(balances["available_balance"], "available_balance")
    if amount > available:
        raise WithdrawalError(
            409, "INSUFFICIENT_AVAILABLE", f"可用余额不足（可用 {available}，申请 {amount}）"
        )

    # 跨境打款：按申请日牌价扣除点差折算
    payout_amount = amount
    fx_rate = None
    spread_bps = 0
    if payout_currency != currency:
        found = fx.lookup_rate(conn, currency, payout_currency, requested_at[:10], recorded_ts)
        if found is None:
            raise WithdrawalError(
                400, "FX_RATE_NOT_FOUND", f"未配置 {currency}/{payout_currency} 在 {requested_at[:10]} 的牌价"
            )
        fx_rate = found["rate"]
        spread_bps = found["spread_bps"]
        payout_decimals = rules.decimals_for_currency(conn, payout_currency)
        payout_amount = quantize(amount * fx.effective_rate(fx_rate, spread_bps), payout_decimals)

    conn.execute(
        "INSERT INTO withdrawals(withdrawal_id, entity_id, amount, currency, payout_currency,"
        " payout_amount, fx_rate, spread_bps, status, requested_at, requested_ts, recorded_at,"
        " recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            withdrawal_id,
            entity_id,
            fmt(amount, decimals),
            currency,
            payout_currency,
            fmt(payout_amount, rules.decimals_for_currency(conn, payout_currency)),
            fmt(fx_rate, 8) if fx_rate is not None else None,
            spread_bps,
            STATUS_PENDING,
            timeutil.display(requested_at),
            requested_ts,
            timeutil.display(recorded_at),
            recorded_ts,
            _next_seq(conn, "withdrawals"),
        ),
    )
    # 原币本金进入提现在途冻结
    ledger.apply_bucket_delta(conn, entity_id, currency, ledger.BUCKET_SETTLED, -amount, decimals)
    ledger.apply_bucket_delta(conn, entity_id, currency, ledger.BUCKET_PENDING_WITHDRAWAL, amount, decimals)

    _auto_match_pending_statements(conn, entity_id, payout_currency, recorded_ts)
    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": STATUS_PENDING,
        "amount": fmt(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt(payout_amount, rules.decimals_for_currency(conn, payout_currency)),
    }


# ---------------------------------------------------------- 银行回单 --------
def _find_subset(items: list, target) -> list | None:
    """在待核销提现中寻找金额合计等于 target 的子集（确定性顺序）。"""
    if not items or target <= ZERO:
        return None
    if len(items) > 20:
        items = items[:20]

    def search(index: int, remaining, chosen: list):
        if remaining == ZERO:
            return list(chosen)
        if index >= len(items) or remaining < ZERO:
            return None
        # 剪枝：剩余可用金额不足
        available = sum((item[1] for item in items[index:]), ZERO)
        if available < remaining:
            return None
        for pick in range(index, len(items)):
            amount = items[pick][1]
            if amount <= remaining:
                chosen.append(items[pick][0])
                found = search(pick + 1, remaining - amount, chosen)
                if found is not None:
                    return found
                chosen.pop()
        return None

    return search(0, target, [])


def _settle_withdrawals(conn: sqlite3.Connection, withdrawals: list, decimals: int) -> None:
    """把匹配的提现单结转为 RECONCILED（本金从提现在途转入累计提现）。"""
    for row in withdrawals:
        entity_id = row["entity_id"]
        currency = row["currency"]
        amount = to_decimal(row["amount"], "amount")
        entity_decimals = rules.decimals_for_currency(conn, currency)
        ledger.apply_bucket_delta(
            conn, entity_id, currency, ledger.BUCKET_PENDING_WITHDRAWAL, -amount, entity_decimals
        )
        ledger.apply_bucket_delta(
            conn, entity_id, currency, ledger.BUCKET_WITHDRAWN, amount, entity_decimals
        )
        conn.execute(
            "UPDATE withdrawals SET status=? WHERE withdrawal_id=?", (STATUS_RECONCILED, row["withdrawal_id"])
        )


def _auto_match_pending_statements(conn: sqlite3.Connection, entity_id: str, currency: str, as_of_ts: str) -> None:
    """提现到达后自动尝试核销此前暂存的 UNMATCHED 水单。"""
    statements = conn.execute(
        "SELECT * FROM bank_statements WHERE entity_id=? AND currency=? AND status=? ORDER BY seq",
        (entity_id, currency, UNMATCHED),
    ).fetchall()
    for statement in statements:
        total = to_decimal(statement["paid_amount"], "paid_amount") + to_decimal(
            statement["bank_fee"], "bank_fee"
        )
        pending = conn.execute(
            "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status=?"
            " ORDER BY requested_ts, withdrawal_id",
            (entity_id, currency, STATUS_PENDING),
        ).fetchall()
        items = [(row["withdrawal_id"], to_decimal(row["payout_amount"], "payout_amount")) for row in pending]
        matched = _find_subset(items, total)
        if matched:
            rows = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id IN ({})".format(",".join(["?"] * len(matched))),
                matched,
            ).fetchall()
            _settle_withdrawals(conn, rows, 2)
            conn.execute(
                "UPDATE bank_statements SET status=?, matched_withdrawal_ids=? WHERE bank_txn_id=?",
                (MATCHED, json.dumps(matched, ensure_ascii=False), statement["bank_txn_id"]),
            )


def import_statements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#33 批量导入银行回单核销对账。"""
    batch_id = str(payload.get("batch_id") or "").strip()
    if not batch_id:
        raise WithdrawalError(400, "INVALID_REQUEST", "batch_id 不能为空")
    atomic = bool(payload.get("atomic"))
    statements = payload.get("statements") or []
    if not isinstance(statements, list):
        raise WithdrawalError(400, "INVALID_REQUEST", "statements 必须是数组")
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    results = []
    for item in statements:
        if not isinstance(item, dict):
            raise WithdrawalError(400, "INVALID_STATEMENT", "statements 元素必须是对象")
        bank_txn_id = str(item.get("bank_txn_id") or "").strip()
        if not bank_txn_id:
            raise WithdrawalError(400, "INVALID_STATEMENT", "bank_txn_id 不能为空")
        entity_id = str(item.get("entity_id") or "").strip()
        currency = str(item.get("currency") or "").strip().upper()
        paid_amount = to_decimal(item.get("paid_amount", "0"), "paid_amount")
        bank_fee = to_decimal(item.get("bank_fee", "0") or "0", "bank_fee")
        if paid_amount < ZERO or bank_fee < ZERO:
            raise WithdrawalError(400, "INVALID_STATEMENT", f"水单 {bank_txn_id} 金额非法")
        total = paid_amount + bank_fee
        withdrawal_ids = item.get("withdrawal_ids") or []

        status = UNMATCHED
        matched_ids: list[str] = []
        if withdrawal_ids:
            rows = []
            missing = False
            for wid in withdrawal_ids:
                row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (wid,)).fetchone()
                if row is None:
                    missing = True
                    break
                rows.append(row)
            if not missing:
                if all(row["status"] == STATUS_PENDING for row in rows):
                    expect = sum((to_decimal(row["payout_amount"], "payout_amount") for row in rows), ZERO)
                    if expect == total:
                        _settle_withdrawals(conn, rows, decimals=2)
                        status = MATCHED
                        matched_ids = [row["withdrawal_id"] for row in rows]
                    else:
                        status = MISMATCH
                else:
                    status = MISMATCH
        else:
            pending = conn.execute(
                "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status=?"
                " ORDER BY requested_ts, withdrawal_id",
                (entity_id, currency, STATUS_PENDING),
            ).fetchall()
            items = [(row["withdrawal_id"], to_decimal(row["payout_amount"], "payout_amount")) for row in pending]
            matched = _find_subset(items, total)
            if matched:
                rows = conn.execute(
                    "SELECT * FROM withdrawals WHERE withdrawal_id IN ({})".format(
                        ",".join(["?"] * len(matched))
                    ),
                    matched,
                ).fetchall()
                _settle_withdrawals(conn, rows, decimals=2)
                status = MATCHED
                matched_ids = matched

        conn.execute(
            "INSERT INTO bank_statements(bank_txn_id, batch_id, entity_id, currency, paid_amount,"
            " bank_fee, status, matched_withdrawal_ids, paid_at, recorded_at, recorded_ts, seq)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(bank_txn_id) DO UPDATE SET status=excluded.status,"
            " matched_withdrawal_ids=excluded.matched_withdrawal_ids, batch_id=excluded.batch_id",
            (
                bank_txn_id,
                batch_id,
                entity_id,
                currency,
                fmt(paid_amount, rules.decimals_for_currency(conn, currency)),
                fmt(bank_fee, rules.decimals_for_currency(conn, currency)),
                status,
                json.dumps(matched_ids, ensure_ascii=False),
                timeutil.display(item.get("paid_at")),
                timeutil.display(recorded_at),
                recorded_ts,
                _next_seq(conn, "bank_statements"),
            ),
        )
        results.append(
            {
                "bank_txn_id": bank_txn_id,
                "status": status,
                "matched_withdrawal_ids": matched_ids,
            }
        )
    return 200, {"ok": True, "batch_id": batch_id, "results": results}


# ------------------------------------------------------------ 退汇冲正 --------
def bank_return(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    """#34 银行退汇冲正与退票费入账。"""
    return_id = str(payload.get("return_id") or "").strip()
    if not return_id:
        raise WithdrawalError(400, "INVALID_REQUEST", "return_id 不能为空")
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)).fetchone()
    if row is None:
        raise WithdrawalError(404, "WITHDRAWAL_NOT_FOUND", f"提现单不存在: {withdrawal_id}")
    if conn.execute("SELECT 1 FROM bank_returns WHERE return_id=?", (return_id,)).fetchone():
        raise WithdrawalError(409, "RETURN_EXISTS", f"退汇记录已存在: {return_id}")
    return_fee = to_decimal(payload.get("return_fee", "0") or "0", "return_fee")
    if return_fee < ZERO:
        raise WithdrawalError(400, "INVALID_AMOUNT", "return_fee 不能为负")
    returned_at = payload.get("returned_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    returned_ts = timeutil.sort_key(returned_at, "returned_at")
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    entity_id = row["entity_id"]
    currency = row["currency"]
    amount = to_decimal(row["amount"], "amount")
    decimals = rules.decimals_for_currency(conn, currency)

    # 本金退回：已入账池补回；提现在途/累计提现相应回退
    if row["status"] == STATUS_RECONCILED:
        ledger.apply_bucket_delta(conn, entity_id, currency, ledger.BUCKET_WITHDRAWN, -amount, decimals)
    else:
        ledger.apply_bucket_delta(
            conn, entity_id, currency, ledger.BUCKET_PENDING_WITHDRAWAL, -amount, decimals
        )
    ledger.apply_bucket_delta(conn, entity_id, currency, ledger.BUCKET_SETTLED, amount, decimals)
    conn.execute("UPDATE withdrawals SET status=? WHERE withdrawal_id=?", (STATUS_RETURNED, withdrawal_id))

    conn.execute(
        "INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, reason, returned_at,"
        " recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?)",
        (
            return_id,
            withdrawal_id,
            fmt(return_fee, decimals),
            payload.get("reason"),
            timeutil.display(returned_at),
            timeutil.display(recorded_at),
            recorded_ts,
            _next_seq(conn, "bank_returns"),
        ),
    )

    if return_fee > ZERO:
        # BANK_RETURN_FEE 总账分录：主体 -fee，外部现金流 -fee，五方之和守恒
        role = ledger.entity_role(conn, entity_id)
        entry = ledger.Entry(
            entry_id=f"LE_BR{_next_seq(conn, 'ledger_entries'):06d}",
            seq=int(conn.execute("SELECT COALESCE(MAX(seq),0) FROM ledger_entries").fetchone()[0]) + 1,
            order_id=withdrawal_id,
            event_type="BANK_RETURN",
            entry_type="BANK_RETURN_FEE",
            period=timeutil.period_of(returned_ts),
            currency=currency,
            country="",
            merchant_id=entity_id if role == ledger.ROLE_MERCHANT else None,
            agent_id=entity_id if role == ledger.ROLE_AGENT else None,
            rider_id=entity_id if role == ledger.ROLE_RIDER else None,
            merchant_delta=-return_fee if role == ledger.ROLE_MERCHANT else ZERO,
            agent_delta=-return_fee if role == ledger.ROLE_AGENT else ZERO,
            rider_delta=-return_fee if role == ledger.ROLE_RIDER else ZERO,
            platform_delta=-return_fee if role in (ledger.ROLE_NONE, ledger.ROLE_PLATFORM) else ZERO,
            tax_delta=ZERO,
            customer_cash_delta=-return_fee,
            occurred_at=timeutil.display(returned_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=returned_ts,
            recorded_ts=recorded_ts,
            stage=ledger.STAGE_RELEASED,
            released_at=timeutil.display(recorded_at),
            released_ts=recorded_ts,
            explanation=payload.get("reason") or "Bank return fee",
            decimals=decimals,
        )
        ledger.write_entry(conn, entry)

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": STATUS_RETURNED,
        "return_fee": fmt(return_fee, decimals),
    }
