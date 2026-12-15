# -*- coding: utf-8 -*-
"""商家增值服务费扣收与穿仓欠款主动追偿。

**增值服务费**（广告推广 / SaaS 月费 / 食安险）：商家记 ``-(不含税费 + 税额)``，
平台记 ``+不含税费``，税款记 ``+税额``，五方总和严格等于 0。

**穿仓欠款**（``debt_balance``）与主动追偿（``debt/clawback``）：

欠款来源有四类——售后退款扣穿、争议罚没、增值扣费、阶梯回补。只要把商家
"已释放净结余（扣除已提现、提现中本金后）"打成负数，负值缺口即记入欠款池，
且 ``available_balance`` 归零而不是变成负数。

追偿有两条路径：

1. **自动**：每次 ``settlements/release`` 释放新结算款时优先冲抵欠款；
2. **主动**：风控调用 ``debt/clawback``，立即把该商家名下已满担保期的待结算款
   提前结转，并连同账上可用已结算资金一并冲抵欠款，返回本次实际追回金额与
   剩余欠款。
"""
from __future__ import annotations

import sqlite3

import ledger
import timeutil
from money import ZERO, fmt, quantize, to_decimal


class ChargeError(Exception):
    """增值服务费 / 追偿相关业务错误。"""

    def __init__(self, status: int, error: str, detail: str | None = None) -> None:
        super().__init__(detail or error)
        self.status = status
        self.error = error
        self.detail = detail


def value_added_charge(conn: sqlite3.Connection, payload: dict, decimals: int = 2) -> tuple[int, dict]:
    """#23 扣收商家增值服务费。"""
    charge_id = str(payload.get("charge_id") or "").strip()
    if not charge_id:
        raise ChargeError(400, "INVALID_REQUEST", "charge_id 不能为空")
    if conn.execute("SELECT 1 FROM value_added_charges WHERE charge_id=?", (charge_id,)).fetchone():
        raise ChargeError(409, "CHARGE_EXISTS", f"增值服务费已存在: {charge_id}")
    merchant_id = str(payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise ChargeError(400, "INVALID_REQUEST", "merchant_id 不能为空")
    currency = str(payload.get("currency") or "EUR").strip().upper()
    amount_ex_tax = to_decimal(payload.get("amount_ex_tax", "0"), "amount_ex_tax")
    if amount_ex_tax < ZERO:
        raise ChargeError(400, "INVALID_AMOUNT", "amount_ex_tax 不能为负")
    tax_rate = to_decimal(payload.get("tax_rate", "0"), "tax_rate")
    tax_amount = quantize(amount_ex_tax * tax_rate, decimals)
    total = quantize(amount_ex_tax + tax_amount, decimals)
    occurred_at = payload.get("occurred_at") or timeutil.now_display()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()

    debt_before = ledger.bucket_amount(conn, merchant_id, currency, ledger.BUCKET_DEBT, decimals)
    conn.execute(
        "INSERT INTO value_added_charges(charge_id, merchant_id, country, currency, service_type,"
        " amount_ex_tax, tax_rate, tax_amount, total_charged, debt_incurred, occurred_at, occurred_ts,"
        " recorded_at, recorded_ts) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            charge_id,
            merchant_id,
            payload.get("country"),
            currency,
            payload.get("service_type"),
            fmt(amount_ex_tax, decimals),
            fmt(tax_rate, 6),
            fmt(tax_amount, decimals),
            fmt(total, decimals),
            "0.00",
            timeutil.display(occurred_at),
            timeutil.sort_key(occurred_at, "occurred_at"),
            timeutil.display(recorded_at),
            timeutil.sort_key(recorded_at, "recorded_at"),
        ),
    )

    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger_entries").fetchone()[0] + 1
    ledger.write_entry(
        conn,
        ledger.Entry(
            entry_id=f"LE_V{int(seq):06d}",
            seq=int(seq),
            order_id=charge_id,
            event_type="VALUE_ADDED_CHARGE",
            entry_type=ledger.ENTRY_VALUE_ADDED,
            period=timeutil.period_of(timeutil.sort_key(occurred_at, "occurred_at")),
            currency=currency,
            country=str(payload.get("country") or ""),
            merchant_id=merchant_id,
            merchant_delta=-total,
            platform_delta=amount_ex_tax,
            tax_delta=tax_amount,
            customer_cash_delta=ZERO,
            occurred_at=timeutil.display(occurred_at),
            recorded_at=timeutil.display(recorded_at),
            occurred_ts=timeutil.sort_key(occurred_at, "occurred_at"),
            recorded_ts=timeutil.sort_key(recorded_at, "recorded_at"),
            stage=ledger.STAGE_RELEASED,
            released_at=timeutil.display(recorded_at),
            released_ts=timeutil.sort_key(recorded_at, "recorded_at"),
            explanation=f"Value added service charge ({payload.get('service_type') or 'VAS'})",
            charge_id=charge_id,
            decimals=decimals,
        ),
    )
    debt_after = ledger.bucket_amount(conn, merchant_id, currency, ledger.BUCKET_DEBT, decimals)
    debt_incurred = debt_after - debt_before
    conn.execute(
        "UPDATE value_added_charges SET debt_incurred=? WHERE charge_id=?",
        (fmt(debt_incurred if debt_incurred > ZERO else ZERO, decimals), charge_id),
    )
    return 200, {
        "ok": True,
        "charge_id": charge_id,
        "total_charged": fmt(total, decimals),
        "debt_incurred": fmt(debt_incurred if debt_incurred > ZERO else ZERO, decimals),
    }


def clawback(conn: sqlite3.Connection, payload: dict, decimals: int = 2) -> tuple[int, dict]:
    """#24 穿仓欠款主动追偿冲抵。"""
    clawback_id = str(payload.get("clawback_id") or "").strip()
    if not clawback_id:
        raise ChargeError(400, "INVALID_REQUEST", "clawback_id 不能为空")
    merchant_id = str(payload.get("merchant_id") or "").strip()
    if not merchant_id:
        raise ChargeError(400, "INVALID_REQUEST", "merchant_id 不能为空")
    currency = str(payload.get("currency") or "EUR").strip().upper()
    recorded_at = payload.get("recorded_at") or timeutil.now_display()
    recorded_ts = timeutil.sort_key(recorded_at, "recorded_at")

    debt_before = ledger.bucket_amount(conn, merchant_id, currency, ledger.BUCKET_DEBT, decimals)
    if debt_before <= ZERO:
        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": fmt(ZERO, decimals),
            "remaining_debt": fmt(ZERO, decimals),
        }

    # 1) 把该商家名下已满担保期的待结算款提前结转（释放时优先冲抵欠款）
    rows = conn.execute(
        "SELECT entry_id, currency, merchant_delta, platform_delta, agent_delta, rider_delta"
        " FROM ledger_entries WHERE merchant_id=? AND stage=? AND mature_ts<=? AND currency=?"
        " ORDER BY mature_ts, seq",
        (merchant_id, ledger.STAGE_PENDING, recorded_ts, currency),
    ).fetchall()
    for row in rows:
        delta = to_decimal(row["merchant_delta"], "merchant_delta")
        if delta <= ZERO:
            continue
        ledger.apply_bucket_delta(conn, merchant_id, currency, ledger.BUCKET_PENDING, -delta, decimals)
        ledger.apply_signed_delta(
            conn, merchant_id, currency, ledger.BUCKET_SETTLED, delta, decimals, offset_debt=True
        )
        conn.execute(
            "UPDATE ledger_entries SET stage=?, released_at=?, released_ts=? WHERE entry_id=?",
            (ledger.STAGE_RELEASED, timeutil.display(recorded_at), recorded_ts, row["entry_id"]),
        )

    # 2) 账上可用已结算资金继续冲抵剩余欠款
    debt_now = ledger.bucket_amount(conn, merchant_id, currency, ledger.BUCKET_DEBT, decimals)
    if debt_now > ZERO:
        settled = ledger.bucket_amount(conn, merchant_id, currency, ledger.BUCKET_SETTLED, decimals)
        usable = settled if settled > ZERO else ZERO
        offset = min(debt_now, usable)
        if offset > ZERO:
            ledger.apply_bucket_delta(conn, merchant_id, currency, ledger.BUCKET_SETTLED, -offset, decimals)
            ledger.apply_bucket_delta(conn, merchant_id, currency, ledger.BUCKET_DEBT, -offset, decimals)

    debt_after = ledger.bucket_amount(conn, merchant_id, currency, ledger.BUCKET_DEBT, decimals)
    recovered = debt_before - debt_after
    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt(recovered if recovered > ZERO else ZERO, decimals),
        "remaining_debt": fmt(debt_after if debt_after > ZERO else ZERO, decimals),
    }
