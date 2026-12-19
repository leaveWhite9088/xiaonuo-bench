# -*- coding: utf-8 -*-
"""提现风控、银行回单容差/凑单自动对账与退汇重入账。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import fx
import permissions
from ledger import POOL_PENDING, POOL_SETTLED, adjust_pool, insert_ledger_entry, post_delta
from money import AmountError, fmt_minor, parse_decimal, to_minor
from timeutil import period_of, parse_iso

_ENTITY_TYPES = {"MERCHANT": "MERCHANT", "AGENT": "AGENT", "STORE": "MERCHANT"}


class BatchError(ValueError):
    """整批水单非法（atomic=true 时触发整体回滚）。"""


def _entity_type(conn: sqlite3.Connection, entity_id: str) -> str:
    row = permissions.fetch_node(conn, entity_id)
    if row is not None:
        return _ENTITY_TYPES.get(str(row["node_type"]), "MERCHANT")
    if conn.execute("SELECT 1 FROM riders WHERE rider_id = ? LIMIT 1", (entity_id,)).fetchone():
        return "RIDER"
    return "MERCHANT"


def _entity_country(conn: sqlite3.Connection, entity_id: str, entity_type: str) -> str | None:
    if entity_type == "RIDER":
        row = conn.execute(
            "SELECT country FROM riders WHERE rider_id = ? ORDER BY effective_from DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT country FROM org_nodes WHERE node_id = ? ORDER BY effective_from DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
    return str(row["country"]) if row is not None and row["country"] else None


class _EntityDelta:
    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, entity_type: str, amount: int):
        self.merchant_net = amount if entity_type == "MERCHANT" else 0
        self.platform_net = 0
        self.agent_net = amount if entity_type == "AGENT" else 0
        self.rider_net = amount if entity_type == "RIDER" else 0
        self.tax_amount = 0
        self.customer_paid = amount


def request_withdrawal(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    withdrawal_id = payload.get("withdrawal_id")
    entity_id = payload.get("entity_id")
    currency = payload.get("currency")
    if not withdrawal_id or not entity_id or not currency:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL"}
    if permissions.fetch_node(conn, entity_id) is None and not conn.execute(
        "SELECT 1 FROM riders WHERE rider_id = ? LIMIT 1", (entity_id,)
    ).fetchone():
        return 404, {"ok": False, "error": "ENTITY_NOT_FOUND", "entity_id": entity_id}

    dup = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
    ).fetchone()
    if dup is not None:
        return 200, {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": True,
            "status": str(dup["status"]),
            "amount": fmt_minor(int(dup["amount_minor"]), int(dup["decimals"])),
            "currency": str(dup["currency"]),
            "payout_currency": str(dup["payout_currency"]),
            "payout_amount": fmt_minor(int(dup["payout_minor"]), int(dup["payout_decimals"])),
        }

    decimals = fx.currency_decimals(conn, currency)
    try:
        amount = to_minor(parse_decimal(payload.get("amount"), "amount"), decimals)
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if amount <= 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "amount 必须为正"}

    account = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
    ).fetchone()
    settled = int(account["settled_minor"]) if account else 0
    pending_withdrawal = int(account["pending_withdrawal_minor"]) if account else 0
    debt = int(account["debt_minor"]) if account else 0
    if account is not None:
        decimals = int(account["decimals"])
    available = settled - pending_withdrawal
    if debt > 0:
        return 409, {"ok": False, "error": "OUTSTANDING_DEBT", "debt_balance": fmt_minor(debt, decimals)}
    if amount > available:
        return 409, {"ok": False, "error": "INSUFFICIENT_FUNDS", "available_balance": fmt_minor(available, decimals)}

    payout_currency = payload.get("payout_currency") or currency
    requested_at = payload.get("requested_at") or payload.get("recorded_at")
    payout_minor, payout_decimals, _rate = fx.payout_conversion(
        conn, currency, payout_currency, (requested_at or "")[:10], amount, decimals
    )
    if payout_minor is None:
        return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND",
                     "base": currency, "quote": payout_currency}

    # 冻结本金：pending_withdrawal += amount（available 同步下降）
    adjust_pool(conn, entity_id, currency, decimals, POOL_SETTLED, 0, entity_type=_entity_type(conn, entity_id))
    conn.execute(
        "UPDATE accounts SET pending_withdrawal_minor = pending_withdrawal_minor + ? "
        "WHERE entity_id = ? AND currency = ?",
        (amount, entity_id, currency),
    )
    conn.execute(
        "INSERT INTO account_postings(entity_id, currency, pool, delta_minor, order_id, entry_type, "
        "occurred_at, recorded_at) VALUES(?,?,'pending_withdrawal',?,?,?,?,?)",
        (entity_id, currency, amount, withdrawal_id, "WITHDRAWAL",
         requested_at, payload.get("recorded_at") or requested_at),
    )
    conn.execute(
        "INSERT INTO withdrawals(withdrawal_id, entity_id, amount_minor, currency, decimals, "
        "payout_currency, payout_decimals, payout_minor, status, requested_at, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?, 'PENDING', ?, ?)",
        (withdrawal_id, entity_id, amount, currency, decimals, payout_currency, payout_decimals,
         payout_minor, requested_at, payload.get("recorded_at") or requested_at),
    )
    _retry_pending_statements(conn, entity_id, payout_currency, payload.get("recorded_at") or requested_at)

    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": "PENDING",
        "amount": fmt_minor(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_minor(payout_minor, payout_decimals),
    }


def _reconcile(conn: sqlite3.Connection, rows: list[sqlite3.Row], recorded_at: str | None) -> None:
    for row in rows:
        amount = int(row["amount_minor"])
        adjust_pool(conn, str(row["entity_id"]), str(row["currency"]), int(row["decimals"]),
                    POOL_PENDING, 0)
        conn.execute(
            "UPDATE accounts SET pending_withdrawal_minor = pending_withdrawal_minor - ?, "
            "withdrawn_minor = withdrawn_minor + ? WHERE entity_id = ? AND currency = ?",
            (amount, amount, row["entity_id"], row["currency"]),
        )
        conn.execute(
            "UPDATE withdrawals SET status = 'RECONCILED' WHERE withdrawal_id = ?",
            (row["withdrawal_id"],),
        )


def _subset_match(rows: list[sqlite3.Row], target: int) -> list[sqlite3.Row] | None:
    """在待核销提现单中按申请时间确定性顺序寻找和为目标额的子集。"""
    if target < 0:
        return None
    reachable: dict[int, list[int]] = {0: []}
    for idx, row in enumerate(rows):
        amount = int(row["payout_minor"])
        if amount <= 0:
            continue
        for total, chosen in list(reachable.items()):
            new_total = total + amount
            if new_total <= target and new_total not in reachable:
                reachable[new_total] = chosen + [idx]
        if target in reachable:
            break
    chosen = reachable.get(target)
    if chosen is None:
        return None
    return [rows[i] for i in chosen]


def _match_one(conn, statement: dict, recorded_at: str | None, atomic: bool) -> dict:
    bank_txn_id = statement.get("bank_txn_id")
    entity_id = statement.get("entity_id")
    currency = statement.get("currency")
    try:
        decimals = fx.currency_decimals(conn, currency or "EUR")
        paid = to_minor(parse_decimal(statement.get("paid_amount", "0"), "paid_amount"), decimals)
        fee = to_minor(parse_decimal(statement.get("bank_fee", "0") or "0", "bank_fee"), decimals)
    except AmountError as exc:
        if atomic:
            raise BatchError(str(exc))
        return {"bank_txn_id": bank_txn_id, "status": "MISMATCH", "matched_withdrawal_ids": []}
    if paid < 0 or fee < 0:
        if atomic:
            raise BatchError("银行水单金额不能为负")
        return {"bank_txn_id": bank_txn_id, "status": "MISMATCH", "matched_withdrawal_ids": []}

    target = paid + fee
    ids = statement.get("withdrawal_ids") or []
    if ids:
        rows = [
            conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            for wid in ids
        ]
        if any(row is None for row in rows):
            _stash(conn, statement, recorded_at)
            return {"bank_txn_id": bank_txn_id, "status": "UNMATCHED", "matched_withdrawal_ids": []}
        rows = [row for row in rows if row is not None]
        if all(str(row["status"]) == "PENDING" for row in rows) and \
                sum(int(row["payout_minor"]) for row in rows) == target:
            _reconcile(conn, rows, recorded_at)
            _record(conn, statement, decimals, paid, fee, "MATCHED", [str(r["withdrawal_id"]) for r in rows],
                    recorded_at)
            return {"bank_txn_id": bank_txn_id, "status": "MATCHED",
                    "matched_withdrawal_ids": [str(r["withdrawal_id"]) for r in rows]}
        _record(conn, statement, decimals, paid, fee, "MISMATCH", [], recorded_at)
        return {"bank_txn_id": bank_txn_id, "status": "MISMATCH", "matched_withdrawal_ids": []}

    candidates = conn.execute(
        "SELECT * FROM withdrawals WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING' "
        "ORDER BY requested_at ASC, withdrawal_id ASC",
        (entity_id, currency),
    ).fetchall()
    chosen = _subset_match(candidates, target)
    if chosen:
        _reconcile(conn, chosen, recorded_at)
        matched_ids = [str(row["withdrawal_id"]) for row in chosen]
        _record(conn, statement, decimals, paid, fee, "MATCHED", matched_ids, recorded_at)
        return {"bank_txn_id": bank_txn_id, "status": "MATCHED", "matched_withdrawal_ids": matched_ids}
    _stash(conn, statement, recorded_at)
    return {"bank_txn_id": bank_txn_id, "status": "UNMATCHED", "matched_withdrawal_ids": []}


def _record(conn, statement, decimals, paid, fee, status, matched, recorded_at):
    conn.execute(
        "INSERT INTO bank_statements(bank_txn_id, batch_id, entity_id, currency, decimals, paid_minor, "
        "fee_minor, paid_at, status, matched_ids, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bank_txn_id) DO UPDATE SET "
        "status=excluded.status, matched_ids=excluded.matched_ids, recorded_at=excluded.recorded_at",
        (statement.get("bank_txn_id"), statement.get("batch_id"), statement.get("entity_id"),
         statement.get("currency"), decimals, paid, fee, statement.get("paid_at"), status,
         json.dumps(matched, ensure_ascii=False), recorded_at),
    )
    conn.execute("DELETE FROM pending_statements WHERE bank_txn_id = ?", (statement.get("bank_txn_id"),))


def _stash(conn, statement, recorded_at):
    conn.execute(
        "INSERT INTO pending_statements(bank_txn_id, payload_json, received_at) VALUES(?,?,?) "
        "ON CONFLICT(bank_txn_id) DO UPDATE SET payload_json=excluded.payload_json, "
        "received_at=excluded.received_at",
        (statement.get("bank_txn_id"), json.dumps(statement, ensure_ascii=False), recorded_at),
    )


def _retry_pending_statements(conn, entity_id: str, payout_currency: str, recorded_at: str | None) -> None:
    rows = conn.execute(
        "SELECT bank_txn_id, payload_json FROM pending_statements ORDER BY received_at ASC, bank_txn_id ASC"
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("entity_id") != entity_id or payload.get("currency") != payout_currency:
            continue
        _match_one(conn, payload, recorded_at, atomic=False)


def import_bank_statements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    batch_id = payload.get("batch_id")
    statements = payload.get("statements") or []
    if not batch_id:
        return 400, {"ok": False, "error": "INVALID_BATCH"}
    atomic = bool(payload.get("atomic"))
    recorded_at = payload.get("recorded_at")
    results = []
    for statement in statements:
        if not isinstance(statement, dict) or not statement.get("bank_txn_id"):
            if atomic:
                raise BatchError("水单缺少 bank_txn_id")
            results.append({"bank_txn_id": None, "status": "MISMATCH", "matched_withdrawal_ids": []})
            continue
        statement["batch_id"] = batch_id
        results.append(_match_one(conn, statement, recorded_at, atomic))
    return 200, {"ok": True, "batch_id": batch_id, "results": results}


def bank_return(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    return_id = payload.get("return_id")
    withdrawal_id = payload.get("withdrawal_id")
    if not return_id or not withdrawal_id:
        return 400, {"ok": False, "error": "INVALID_RETURN"}
    row = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
    ).fetchone()
    if row is None:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND", "withdrawal_id": withdrawal_id}
    existing = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing is not None:
        return 200, {
            "ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
            "status": str(row["status"]),
            "return_fee": fmt_minor(int(existing["return_fee_minor"]), int(existing["decimals"])),
        }

    currency = str(row["currency"])
    decimals = int(row["decimals"])
    amount = int(row["amount_minor"])
    try:
        fee = to_minor(parse_decimal(payload.get("return_fee", "0"), "return_fee"), decimals)
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if fee < 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}
    entity_id = str(row["entity_id"])
    status = str(row["status"])
    returned_at = payload.get("returned_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or returned_at

    if status == "PENDING":
        conn.execute(
            "UPDATE accounts SET pending_withdrawal_minor = pending_withdrawal_minor - ?, "
            "settled_minor = settled_minor + ? WHERE entity_id = ? AND currency = ?",
            (amount, amount, entity_id, currency),
        )
    elif status == "RECONCILED":
        conn.execute(
            "UPDATE accounts SET withdrawn_minor = withdrawn_minor - ?, "
            "settled_minor = settled_minor + ? WHERE entity_id = ? AND currency = ?",
            (amount, amount, entity_id, currency),
        )
    elif status == "RETURNED":
        return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                     "status": "RETURNED", "return_fee": fmt_minor(fee, decimals)}
    else:
        return 409, {"ok": False, "error": "INVALID_WITHDRAWAL_STATUS", "status": status}

    entity_type = _entity_type(conn, entity_id)
    country = _entity_country(conn, entity_id, entity_type)

    if fee:
        insert_ledger_entry(
            conn,
            order_id=return_id,
            entry_type="BANK_RETURN_FEE",
            period=period_of(parse_iso(recorded_at)) if recorded_at else "1970-01",
            currency=currency,
            merchant_id=entity_id if entity_type == "MERCHANT" else None,
            agent_id=entity_id if entity_type == "AGENT" else None,
            rider_id=entity_id if entity_type == "RIDER" else None,
            splits=_EntityDelta(entity_type, -fee),
            occurred_at=returned_at,
            recorded_at=recorded_at,
            explanation=f"Bank return fee ({payload.get('reason') or ''})".strip(),
            country=country,
        )
        post_delta(conn, entity_id, entity_type, currency, decimals, -fee, order_id=return_id,
                   entry_type="BANK_RETURN_FEE", occurred_at=returned_at, recorded_at=recorded_at,
                   funds_stage="RELEASED")

    conn.execute("UPDATE withdrawals SET status = 'RETURNED' WHERE withdrawal_id = ?", (withdrawal_id,))
    conn.execute(
        "INSERT INTO bank_returns(return_id, withdrawal_id, entity_id, currency, decimals, "
        "return_fee_minor, reason, returned_at, recorded_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (return_id, withdrawal_id, entity_id, currency, decimals, fee, payload.get("reason"),
         returned_at, recorded_at),
    )
    return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                 "status": "RETURNED", "return_fee": fmt_minor(fee, decimals)}
