# -*- coding: utf-8 -*-
"""投诉争议立案冻结、仲裁结案与责任扣罚。

闭环原则（财务与风控红线）：**仲裁结案必须全部进总账**，严禁只改账户表
不写总账。因此：

* ``disputes/open``      —— 写一条 ``DISPUTE_FREEZE`` 分录（冻结额度变动）；
* ``disputes/<id>/resolve`` —— 写一条 ``DISPUTE_RESOLUTION`` 分录，包含罚没
  三方分配与解冻动作，五方变动之和严格为 0。

裁决口径：

====================  ==================================================
verdict               分录内容
====================  ==================================================
DISMISS               无责撤案：全额解冻，无资金罚没
MERCHANT_PENALTY      商家全责：商家 ``-penalty``、平台 ``+penalty``，全额解冻
SPLIT_LIABILITY       商代共担：商家 ``-penalty*ratio``、代理 ``-penalty*(1-ratio)``、
                      平台 ``+penalty``，全额解冻
====================  ==================================================
"""
from __future__ import annotations

import sqlite3

import ledger
import timeutil
from money import ZERO, fmt, quantize, to_decimal
ONE = to_decimal("1")

VERDICT_DISMISS = "DISMISS"
VERDICT_MERCHANT_PENALTY = "MERCHANT_PENALTY"
VERDICT_SPLIT_LIABILITY = "SPLIT_LIABILITY"
VERDICTS = (VERDICT_DISMISS, VERDICT_MERCHANT_PENALTY, VERDICT_SPLIT_LIABILITY)

STATUS_OPEN = "OPEN"
STATUS_RESOLVED = "RESOLVED"


class DisputeError(Exception):
    """争议相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def _next_seq(conn: sqlite3.Connection, table: str) -> int:
    row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) FROM {table}").fetchone()
    return int(row[0]) + 1


def open_dispute(conn: sqlite3.Connection, payload: dict, order=None) -> tuple[int, dict]:
    """#20 立案发起投诉争议冻结。"""
    dispute_id = str(payload.get("dispute_id") or "").strip()
    if not dispute_id:
        raise DisputeError(400, "INVALID_REQUEST", "dispute_id 不能为空")
    if conn.execute("SELECT 1 FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone():
        raise DisputeError(409, "DISPUTE_EXISTS", f"争议已存在: {dispute_id}")
    merchant_id = str(payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise DisputeError(400, "INVALID_REQUEST", "merchant_id 不能为空")
    freeze_amount = to_decimal(payload.get("freeze_amount", "0"), "freeze_amount")
    if freeze_amount < ZERO:
        raise DisputeError(400, "INVALID_AMOUNT", "freeze_amount 不能为负")
    currency = str(payload.get("currency") or "EUR").strip().upper()
    opened_at = payload.get("opened_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    order_id = payload.get("order_id")

    conn.execute(
        "INSERT INTO disputes(dispute_id, order_id, merchant_id, freeze_amount, currency, reason,"
        " status, opened_at, opened_ts, recorded_at, recorded_ts, seq) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            dispute_id,
            order_id,
            merchant_id,
            fmt(freeze_amount, 2),
            currency,
            payload.get("reason"),
            STATUS_OPEN,
            timeutil.display(opened_at),
            timeutil.sort_key(opened_at, "opened_at"),
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
            _next_seq(conn, "disputes"),
        ),
    )

    # 冻结额度入总账（可超额挂冻：冻结是可用余额的占用，不限制负数）
    decimals = 2
    seq = _next_seq(conn, "ledger_entries")
    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=f"LE_D{seq:04d}",
            seq=900000 + seq,
            order_id=str(order_id or dispute_id),
            event_type="DISPUTE_FREEZE",
            entry_type="DISPUTE_FREEZE",
            period=timeutil.period_of(timeutil.sort_key(opened_at, "opened_at")),
            currency=currency,
            country=(order["country"] if order is not None else str(payload.get("country") or "")),
            merchant_id=merchant_id,
            frozen_delta=freeze_amount,
            occurred_at=timeutil.display(opened_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=timeutil.sort_key(opened_at, "opened_at"),
            recorded_ts=timeutil.sort_key(recorded_at, "recorded_at"),
            stage=ledger.STAGE_RELEASED,
            released_at=timeutil.display(recorded_at),
            released_ts=timeutil.sort_key(recorded_at, "recorded_at"),
            explanation=payload.get("reason") or "Dispute freeze",
            dispute_id=dispute_id,
            decimals=decimals,
        ),
    )
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "status": STATUS_OPEN,
        "frozen_amount": fmt(freeze_amount, 2),
    }


def resolve_dispute(conn: sqlite3.Connection, dispute_id: str, payload: dict, order=None) -> tuple[int, dict]:
    """#21 仲裁结案与责任扣罚（全链路进总账）。"""
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
    if row is None:
        raise DisputeError(404, "DISPUTE_NOT_FOUND", f"争议不存在: {dispute_id}")
    if row["status"] == STATUS_RESOLVED:
        return 200, {"ok": True, "dispute_id": dispute_id, "status": STATUS_RESOLVED,
                     "verdict": row["verdict"]}
    verdict = str(payload.get("verdict") or "").strip().upper()
    if verdict not in VERDICTS:
        raise DisputeError(400, "INVALID_REQUEST", f"verdict 非法: {verdict}")
    penalty = to_decimal(payload.get("penalty_total", "0"), "penalty_total")
    if penalty < ZERO:
        raise DisputeError(400, "INVALID_AMOUNT", "penalty_total 不能为负")
    merchant_ratio = to_decimal(payload.get("merchant_penalty_ratio", "1"), "merchant_penalty_ratio")
    if merchant_ratio < ZERO or merchant_ratio > ONE:
        raise DisputeError(400, "INVALID_REQUEST", "merchant_penalty_ratio 必须在 [0,1] 之间")

    currency = row["currency"]
    merchant_id = row["merchant_id"]
    freeze = to_decimal(row["freeze_amount"], "freeze_amount")
    occurred_at = payload.get("occurred_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()

    merchant_penalty = ZERO
    agent_penalty = ZERO
    platform_penalty = ZERO
    if verdict == VERDICT_MERCHANT_PENALTY:
        merchant_penalty = penalty
        platform_penalty = penalty
    elif verdict == VERDICT_SPLIT_LIABILITY:
        merchant_penalty = quantize(penalty * merchant_ratio, 2)
        agent_penalty = penalty - merchant_penalty
        platform_penalty = penalty

    agent_id = order["agent_id"] if order is not None else None
    stage = ledger.STAGE_RELEASED
    if order is not None:
        settlement = conn.execute(
            "SELECT stage FROM ledger_entries WHERE order_id=? AND entry_type=? ORDER BY seq DESC LIMIT 1",
            (row["order_id"], ledger.ENTRY_SETTLEMENT),
        ).fetchone()
        if settlement is not None:
            stage = settlement["stage"]

    seq = _next_seq(conn, "ledger_entries")
    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=f"LE_D{seq:04d}R",
            seq=900000 + seq,
            order_id=str(row["order_id"] or dispute_id),
            event_type="DISPUTE_RESOLVE",
            entry_type=ledger.ENTRY_DISPUTE,
            period=row["opened_at"][:7] if row["opened_at"] else "",
            currency=currency,
            country=(order["country"] if order is not None else ""),
            merchant_id=merchant_id,
            agent_id=agent_id if agent_penalty > ZERO else None,
            merchant_delta=-merchant_penalty,
            platform_delta=platform_penalty,
            agent_delta=-agent_penalty,
            tax_delta=ZERO,
            customer_cash_delta=ZERO,
            frozen_delta=-freeze,
            occurred_at=timeutil.display(occurred_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=timeutil.sort_key(occurred_at, "occurred_at"),
            recorded_ts=timeutil.sort_key(recorded_at, "recorded_at"),
            stage=stage,
            released_at=timeutil.display(recorded_at) if stage == ledger.STAGE_RELEASED else None,
            released_ts=timeutil.sort_key(recorded_at, "recorded_at") if stage == ledger.STAGE_RELEASED else None,
            explanation=f"Dispute resolution ({verdict})",
            dispute_id=dispute_id,
            decimals=2,
        ),
    )
    conn.execute(
        "UPDATE disputes SET status=?, verdict=?, penalty_total=?, merchant_penalty_ratio=?,"
        " resolved_at=?, resolved_ts=? WHERE dispute_id=?",
        (
            STATUS_RESOLVED,
            verdict,
            fmt(penalty, 2),
            fmt(merchant_ratio, 4),
            timeutil.display(occurred_at),
            timeutil.sort_key(occurred_at, "occurred_at"),
            dispute_id,
        ),
    )
    return 200, {"ok": True, "dispute_id": dispute_id, "status": STATUS_RESOLVED, "verdict": verdict}


def get_dispute(conn: sqlite3.Connection, dispute_id: str, query: dict) -> tuple[int, dict]:
    """#22 查询争议详情。"""
    row = conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()
    if row is None:
        raise DisputeError(404, "DISPUTE_NOT_FOUND", f"争议不存在: {dispute_id}")
    freeze = to_decimal(row["freeze_amount"], "freeze_amount")
    if row["status"] == STATUS_RESOLVED:
        freeze = ZERO
    return 200, {
        "ok": True,
        "dispute_id": dispute_id,
        "order_id": row["order_id"],
        "merchant_id": row["merchant_id"],
        "currency": row["currency"],
        "status": row["status"],
        "verdict": row["verdict"],
        "frozen_amount": fmt(freeze, 2),
        "penalty_total": fmt(to_decimal(row["penalty_total"], "penalty_total"), 2),
    }
