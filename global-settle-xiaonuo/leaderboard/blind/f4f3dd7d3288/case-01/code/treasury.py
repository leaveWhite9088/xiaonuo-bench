# -*- coding: utf-8 -*-
"""司库资金：多主体提现风控（#32）、银行回单容差凑单对账（#33）、退汇冲正（#34）。

- 提现受理即冻结原币本金进 PENDING_WITHDRAWAL；有穿仓欠款或超额申请当场 409；
- 回单显式单号须严格等值核验；未传单号则在同主体同打款币种 PENDING 提现中
  按申请时间确定性顺序做子集凑单（sum(payout) == paid_amount + bank_fee）；
- 未命中暂存 UNMATCHED，新提现单到达时自动重试配平；
- 退汇把本金退回已结算池（优先冲抵欠款），退汇费写 BANK_RETURN_FEE 总账分录。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

import accounts
from db import check_stage_fault
from fx import find_rate
from ledger import get_entry, write_entry
from money import MoneyError, fmt_fx, fmt_money, parse_decimal, quantize
from settlement import SplitResult
from timeutil import parse_ts


class TreasuryError(Exception):
    def __init__(self, status: int, payload: dict) -> None:
        super().__init__(payload.get("error"))
        self.status = status
        self.payload = payload


def _payout_decimals(conn: sqlite3.Connection, currency: str) -> int:
    return accounts.currency_decimals(conn, currency)


# ---------------------------------------------------------------- #32 提现申请

def request_withdrawal(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    withdrawal_id = payload.get("withdrawal_id")
    entity_id = payload.get("entity_id")
    currency = payload.get("currency")
    if not withdrawal_id or not entity_id or not currency:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "withdrawal_id/entity_id/currency 必填"}
    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if existing is not None:
        return 200, _withdrawal_payload(existing, duplicate=True)
    try:
        amount = parse_decimal(payload.get("amount"), "amount")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    if amount <= 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "amount 必须为正数"}

    requested_at = payload.get("requested_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or requested_at
    payout_currency = payload.get("payout_currency") or currency

    # 风控拦截：穿仓欠款未结清 / 超出可用余额（同事务串行，绝不扣穿）
    sums = accounts.all_bucket_sums(conn, entity_id, currency)
    if sums["DEBT"] > 0:
        return 409, {"ok": False, "error": "DEBT_OUTSTANDING", "entity_id": entity_id,
                     "debt_balance": str(sums["DEBT"])}
    available = sums["SETTLED"] - sums["FROZEN"] - sums["PENDING_WITHDRAWAL"]
    if available < 0:
        available = Decimal("0")
    if amount > available:
        return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE",
                     "entity_id": entity_id, "available_balance": str(available)}

    # 跨币种打款：最新牌价扣点差折算
    fx_used = None
    if payout_currency != currency:
        view = find_rate(conn, currency, payout_currency, (requested_at or "")[:10])
        if view is None:
            return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND",
                         "detail": f"缺少 {currency}->{payout_currency} 牌价"}
        fx_used = view.effective_rate
        payout_amount = quantize(amount * fx_used, _payout_decimals(conn, payout_currency))
    else:
        payout_amount = quantize(amount, _payout_decimals(conn, payout_currency))

    conn.execute(
        """INSERT INTO withdrawals
           (withdrawal_id, entity_id, amount, currency, payout_currency, payout_amount,
            fx_rate_used, status, requested_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)""",
        (withdrawal_id, entity_id, str(amount), currency, payout_currency,
         str(payout_amount), fmt_fx(fx_used) if fx_used else None,
         requested_at, recorded_at),
    )
    accounts.add_movement(conn, entity_id, currency, "PENDING_WITHDRAWAL", amount,
                          "WITHDRAWAL_REQUEST", withdrawal_id, recorded_at)

    # 新提现单到达：自动重试该主体 UNMATCHED 回单配平
    _retry_unmatched(conn, entity_id, recorded_at)

    row = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    return 200, _withdrawal_payload(row, duplicate=False)


def _withdrawal_payload(row: sqlite3.Row, duplicate: bool) -> dict:
    return {
        "ok": True,
        "withdrawal_id": row["withdrawal_id"],
        "duplicate": duplicate,
        "status": row["status"],
        "amount": row["amount"],
        "currency": row["currency"],
        "payout_currency": row["payout_currency"],
        "payout_amount": row["payout_amount"],
    }


# ---------------------------------------------------------------- #33 银行回单

def import_bank_statements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    batch_id = payload.get("batch_id")
    statements = payload.get("statements") or []
    atomic = bool(payload.get("atomic"))
    recorded_at = payload.get("recorded_at")
    if not batch_id:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "batch_id 必填"}

    results = []
    for i, stmt in enumerate(statements):
        try:
            results.append(_process_statement(conn, stmt, batch_id, recorded_at))
        except TreasuryError as e:
            if atomic:
                raise  # 整批回滚（外层事务）
            results.append({"bank_txn_id": stmt.get("bank_txn_id"),
                            "status": "MISMATCH", "error": e.payload.get("error")})
    return 200, {"ok": True, "batch_id": batch_id, "results": results}


def _process_statement(conn: sqlite3.Connection, stmt: dict, batch_id: str,
                       recorded_at: str | None) -> dict:
    txn_id = stmt.get("bank_txn_id")
    entity_id = stmt.get("entity_id")
    if not txn_id or not entity_id:
        raise TreasuryError(400, {"ok": False, "error": "MISSING_FIELD",
                                  "detail": "bank_txn_id/entity_id 必填"})
    dup = conn.execute(
        "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
        (txn_id,)).fetchone()
    if dup is not None:
        return {"bank_txn_id": txn_id, "status": dup["status"],
                "matched_withdrawal_ids": json.loads(dup["matched_withdrawal_ids_json"] or "[]"),
                "duplicate": True}
    try:
        paid = parse_decimal(stmt.get("paid_amount"), "paid_amount")
        fee = parse_decimal(stmt.get("bank_fee") or "0", "bank_fee")
    except MoneyError as e:
        raise TreasuryError(400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)})
    if paid < 0 or fee < 0:
        raise TreasuryError(400, {"ok": False, "error": "INVALID_AMOUNT",
                                  "detail": "回单金额不允许为负"})
    currency = stmt.get("currency")
    withdrawal_ids = stmt.get("withdrawal_ids") or []
    target = paid + fee

    status = "UNMATCHED"
    matched: list[str] = []
    if withdrawal_ids:
        rows = []
        missing = False
        for wid in withdrawal_ids:
            row = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if row is None:
                missing = True
                break
            rows.append(row)
        if not missing and all(r["status"] == "PENDING" for r in rows):
            total = sum(parse_decimal(r["payout_amount"]) for r in rows)
            if total == target:
                status, matched = "MATCHED", list(withdrawal_ids)
                _reconcile_withdrawals(conn, rows, txn_id, recorded_at)
            else:
                status = "MISMATCH"
        elif not missing:
            status = "MISMATCH"
    else:
        hit = _find_subset(conn, entity_id, currency, target)
        if hit:
            status, matched = "MATCHED", [r["withdrawal_id"] for r in hit]
            _reconcile_withdrawals(conn, hit, txn_id, recorded_at)

    conn.execute(
        """INSERT INTO bank_statements
           (bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee, paid_at,
            status, withdrawal_ids_json, matched_withdrawal_ids_json, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (txn_id, batch_id, entity_id, currency, str(paid), str(fee), stmt.get("paid_at"),
         status, json.dumps(withdrawal_ids), json.dumps(matched),
         recorded_at or stmt.get("paid_at")),
    )
    out = {"bank_txn_id": txn_id, "status": status}
    if matched:
        out["matched_withdrawal_ids"] = matched
    return out


def _reconcile_withdrawals(conn: sqlite3.Connection, rows: list[sqlite3.Row],
                           txn_id: str, recorded_at: str | None) -> None:
    """核销：原币本金从 PENDING_WITHDRAWAL 转入 WITHDRAWN，状态置 RECONCILED。"""
    for row in rows:
        principal = parse_decimal(row["amount"])
        at = recorded_at or row["recorded_at"]
        conn.execute(
            "UPDATE withdrawals SET status = 'RECONCILED' WHERE withdrawal_id = ?",
            (row["withdrawal_id"],),
        )
        accounts.add_movement(conn, row["entity_id"], row["currency"],
                              "PENDING_WITHDRAWAL", -principal,
                              "WITHDRAWAL_RECONCILE", txn_id, at)
        accounts.add_movement(conn, row["entity_id"], row["currency"],
                              "WITHDRAWN", principal,
                              "WITHDRAWAL_RECONCILE", txn_id, at)


def _find_subset(conn: sqlite3.Connection, entity_id: str, payout_currency: str,
                 target: Decimal) -> list[sqlite3.Row] | None:
    """同主体同打款币种 PENDING 提现按申请时间排序，确定性子集凑单（DP 子集和）。"""
    rows = conn.execute(
        """SELECT * FROM withdrawals
           WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
           ORDER BY requested_at, withdrawal_id""",
        (entity_id, payout_currency),
    ).fetchall()[:40]
    if target <= 0 or not rows:
        return None
    # DP: 可达金额 -> 前驱（确定性顺序保证唯一构造）
    reachable: dict[Decimal, tuple[Decimal, sqlite3.Row] | None] = {Decimal("0"): None}
    for row in rows:
        amount = parse_decimal(row["payout_amount"])
        for existing in sorted(list(reachable.keys())):
            nxt = existing + amount
            if nxt > target or nxt in reachable:
                continue
            reachable[nxt] = (existing, row)
            if nxt == target:
                break
        if target in reachable:
            break
    if target not in reachable:
        return None
    picked: list[sqlite3.Row] = []
    cursor = target
    while cursor != 0:
        prev, row = reachable[cursor]
        picked.append(row)
        cursor = prev
    picked.reverse()
    return picked


def _retry_unmatched(conn: sqlite3.Connection, entity_id: str, recorded_at: str) -> None:
    """新提现单到达后：重试该主体 UNMATCHED 回单（显式单号与自动凑单两路）。"""
    rows = conn.execute(
        "SELECT * FROM bank_statements WHERE entity_id = ? AND status = 'UNMATCHED' ORDER BY rowid",
        (entity_id,),
    ).fetchall()
    for stmt in rows:
        target = parse_decimal(stmt["paid_amount"]) + parse_decimal(stmt["bank_fee"])
        explicit = json.loads(stmt["withdrawal_ids_json"] or "[]")
        matched: list[sqlite3.Row] | None = None
        if explicit:
            cand = []
            ok = True
            for wid in explicit:
                row = conn.execute(
                    "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                if row is None:
                    ok = False
                    break
                cand.append(row)
            if ok and all(r["status"] == "PENDING" for r in cand):
                if sum(parse_decimal(r["payout_amount"]) for r in cand) == target:
                    matched = cand
        else:
            matched = _find_subset(conn, entity_id, stmt["currency"], target)
        if matched:
            _reconcile_withdrawals(conn, matched, stmt["bank_txn_id"], recorded_at)
            conn.execute(
                "UPDATE bank_statements SET status = 'MATCHED', matched_withdrawal_ids_json = ? "
                "WHERE bank_txn_id = ?",
                (json.dumps([r["withdrawal_id"] for r in matched]), stmt["bank_txn_id"]),
            )


# ---------------------------------------------------------------- #34 退汇冲正

def bank_return(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    return_id = payload.get("return_id")
    withdrawal_id = payload.get("withdrawal_id")
    if not return_id or not withdrawal_id:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "return_id/withdrawal_id 必填"}
    existing = conn.execute(
        "SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing is not None:
        return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                     "status": "RETURNED", "return_fee": existing["return_fee"],
                     "duplicate": True}
    wd = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if wd is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "withdrawal_id": withdrawal_id}
    try:
        fee = parse_decimal(payload.get("return_fee") or "0", "return_fee")
    except MoneyError as e:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(e)}
    if fee < 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": "return_fee 不允许为负"}
    returned_at = payload.get("returned_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or returned_at

    entity_id = wd["entity_id"]
    currency = wd["currency"]
    decimals = accounts.currency_decimals(conn, currency)
    principal = parse_decimal(wd["amount"])

    # 本金退回已结算池（正向入账优先冲抵既有欠款）
    if wd["status"] == "PENDING":
        accounts.add_movement(conn, entity_id, currency, "PENDING_WITHDRAWAL", -principal,
                              "BANK_RETURN", return_id, recorded_at)
        accounts.apply_settled_delta(conn, entity_id, currency, principal,
                                     "BANK_RETURN", return_id, recorded_at)
    elif wd["status"] == "RECONCILED":
        accounts.add_movement(conn, entity_id, currency, "WITHDRAWN", -principal,
                              "BANK_RETURN", return_id, recorded_at)
        accounts.apply_settled_delta(conn, entity_id, currency, principal,
                                     "BANK_RETURN", return_id, recorded_at)
    elif wd["status"] == "RETURNED":
        return 409, {"ok": False, "error": "ALREADY_RETURNED", "withdrawal_id": withdrawal_id}

    # 退汇手续费：按原结算币种扣减并写 BANK_RETURN_FEE 总账分录（五方和 = 外部现金流）
    if fee > 0:
        splits, party_field = _fee_splits(conn, entity_id, fee)
        check_stage_fault("FAIL_MID_BANK_RETURN")
        party_kwargs = {party_field: entity_id} if party_field else {}
        node = None
        from orgs import current_org
        node = current_org(conn, entity_id)
        entry_id = write_entry(
            conn, order=None, entry_type="BANK_RETURN_FEE", splits=splits,
            currency=currency, decimals=decimals, occurred_at=returned_at,
            recorded_at=recorded_at,
            explanation=f"Bank return fee ({payload.get('reason') or ''})".strip(),
            ref_id=return_id, country=node["country"] if node else None,
            post_pending=False, **party_kwargs,
        )
        accounts.apply_settled_delta(conn, entity_id, currency, -fee,
                                     "BANK_RETURN_FEE", entry_id, recorded_at,
                                     debt_allowed=True)

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED' WHERE withdrawal_id = ?",
        (withdrawal_id,),
    )
    conn.execute(
        """INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (return_id, withdrawal_id, fmt_money(fee, decimals), payload.get("reason"),
         returned_at, recorded_at),
    )
    return 200, {"ok": True, "return_id": return_id, "withdrawal_id": withdrawal_id,
                 "status": "RETURNED", "return_fee": fmt_money(fee, decimals)}


def _fee_splits(conn: sqlite3.Connection, entity_id: str, fee: Decimal) -> tuple[SplitResult, str | None]:
    """退汇费五方分录：责任主体记 -fee，外部现金流记 -fee，其余为 0。

    返回 (分录, 主体列名) 以便账本行同时落归属 id。
    """
    from orgs import current_org, current_rider

    base = dict(customer_paid=-fee, merchant_net=Decimal("0"), platform_net=Decimal("0"),
                agent_net=Decimal("0"), rider_net=Decimal("0"), tax_amount=Decimal("0"),
                tax_breakdown={}, goods_gross=Decimal("0"), goods_net=Decimal("0"))
    party_field: str | None
    if current_rider(conn, entity_id) is not None:
        base["rider_net"] = -fee
        party_field = "rider_id"
    else:
        node = current_org(conn, entity_id)
        if node is not None and node["node_type"] == "AGENT":
            base["agent_net"] = -fee
            party_field = "agent_id"
        else:
            base["merchant_net"] = -fee
            party_field = "merchant_id"
    result = SplitResult(**base)
    result.check_conservation()
    return result, party_field
