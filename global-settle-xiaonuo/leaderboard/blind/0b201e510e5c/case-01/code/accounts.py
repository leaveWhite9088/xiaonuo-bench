# -*- coding: utf-8 -*-
"""实体多资金池账户（pending / settled / frozen / debt / withdrawn）与五方总账分录引擎。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from orgs import check_actor_can_view_entity
from utils import AppError, fmt_dec, next_period, parse_iso, period_of


def resolve_open_accounting_period(
    conn: sqlite3.Connection,
    country: str,
    occurred_at: str,
    recorded_at: str,
    explicit_period: str | None = None,
) -> str:
    """
    解析业务事件的落账会计月：
    若自然归属月尚未关账，直接落入自然归属月；
    若自然归属月已关账，则严格禁止写入关账期，自动顺延路由至该国从 max(自然归属月, 系统记录月) 起的第一个未关账会计月！
    """
    nat_per = explicit_period or period_of(occurred_at)
    cc = (country or "").strip().upper()
    if not cc:
        return nat_per

    closed_set = {
        r["period"]
        for r in conn.execute("SELECT period FROM closed_periods WHERE country = ?", (cc,)).fetchall()
    }
    if nat_per not in closed_set:
        return nat_per

    rec_per = period_of(recorded_at) if recorded_at else nat_per
    cand = max(nat_per, rec_per)
    guard = 0
    while cand in closed_set and guard < 240:
        cand = next_period(cand)
        guard += 1
    return cand


def infer_currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    ccy = (currency or "").strip().upper()
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
        (ccy,),
    ).fetchone()
    if row:
        return int(row["currency_decimals"])
    row2 = conn.execute(
        "SELECT currency_decimals FROM account_balances WHERE currency = ? LIMIT 1",
        (ccy,),
    ).fetchone()
    if row2:
        return int(row2["currency_decimals"])
    if ccy in ("JPY", "KRW", "VND", "CLP", "ISK"):
        return 0
    return 2


def ensure_account(conn: sqlite3.Connection, entity_id: str, currency: str, decimals: int = 2) -> dict:
    if not entity_id or not currency:
        raise AppError(400, "INVALID_ACCOUNT", "entity_id and currency required")
    row = conn.execute(
        "SELECT * FROM account_balances WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()
    if row:
        return dict(row)
    zero = fmt_dec(Decimal("0"), decimals)
    conn.execute(
        """
        INSERT INTO account_balances (
            entity_id, currency, currency_decimals,
            pending_balance, settled_balance, frozen_balance,
            debt_balance, withdrawn_total, pending_withdrawal
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (entity_id, currency, decimals, zero, zero, zero, zero, zero, zero),
    )
    return {
        "entity_id": entity_id,
        "currency": currency,
        "currency_decimals": decimals,
        "pending_balance": zero,
        "settled_balance": zero,
        "frozen_balance": zero,
        "debt_balance": zero,
        "withdrawn_total": zero,
        "pending_withdrawal": zero,
    }


def apply_account_movement(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    currency: str,
    decimals: int,
    pending_delta: Decimal = Decimal("0"),
    settled_delta: Decimal = Decimal("0"),
    frozen_delta: Decimal = Decimal("0"),
    debt_delta: Decimal = Decimal("0"),
    withdrawn_delta: Decimal = Decimal("0"),
    pending_withdrawal_delta: Decimal = Decimal("0"),
    ref_type: str,
    ref_id: str | None = None,
    order_id: str | None = None,
    occurred_at: str,
    recorded_at: str,
) -> None:
    """原子更新实体多资金池余额快照并记录资金流水（支持 as_of 时间旅行回溯）。"""
    if not entity_id:
        return
    if (
        pending_delta == 0
        and settled_delta == 0
        and frozen_delta == 0
        and debt_delta == 0
        and withdrawn_delta == 0
        and pending_withdrawal_delta == 0
    ):
        ensure_account(conn, entity_id, currency, decimals)
        return

    acc = ensure_account(conn, entity_id, currency, decimals)
    new_pending = Decimal(acc["pending_balance"]) + pending_delta
    new_settled = Decimal(acc["settled_balance"]) + settled_delta
    new_frozen = Decimal(acc["frozen_balance"]) + frozen_delta
    new_debt = Decimal(acc["debt_balance"]) + debt_delta
    new_withdrawn = Decimal(acc["withdrawn_total"]) + withdrawn_delta
    new_pw = Decimal(acc["pending_withdrawal"]) + pending_withdrawal_delta

    conn.execute(
        """
        UPDATE account_balances SET
            currency_decimals = ?,
            pending_balance = ?,
            settled_balance = ?,
            frozen_balance = ?,
            debt_balance = ?,
            withdrawn_total = ?,
            pending_withdrawal = ?
        WHERE entity_id = ? AND currency = ?
        """,
        (
            decimals,
            fmt_dec(new_pending, decimals),
            fmt_dec(new_settled, decimals),
            fmt_dec(new_frozen, decimals),
            fmt_dec(new_debt, decimals),
            fmt_dec(new_withdrawn, decimals),
            fmt_dec(new_pw, decimals),
            entity_id,
            currency,
        ),
    )

    conn.execute(
        """
        INSERT INTO account_movements (
            entity_id, currency, currency_decimals,
            pending_delta, settled_delta, frozen_delta,
            debt_delta, withdrawn_delta, pending_withdrawal_delta,
            ref_type, ref_id, order_id, occurred_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_id,
            currency,
            decimals,
            fmt_dec(pending_delta, decimals),
            fmt_dec(settled_delta, decimals),
            fmt_dec(frozen_delta, decimals),
            fmt_dec(debt_delta, decimals),
            fmt_dec(withdrawn_delta, decimals),
            fmt_dec(pending_withdrawal_delta, decimals),
            ref_type,
            ref_id,
            order_id,
            occurred_at,
            recorded_at,
        ),
    )


def apply_settled_delta_with_debt(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    currency: str,
    decimals: int,
    delta: Decimal,
    ref_type: str,
    ref_id: str | None = None,
    order_id: str | None = None,
    occurred_at: str,
    recorded_at: str,
    respect_frozen: bool = False,
) -> Decimal:
    """向已结算资金池施加变动 delta，自动处理欠款冲抵与穿仓挂账。返回本次新增挂账的 debt_incurred (>=0)。"""
    if not entity_id or delta == Decimal("0"):
        if entity_id:
            ensure_account(conn, entity_id, currency, decimals)
        return Decimal("0")

    acc = ensure_account(conn, entity_id, currency, decimals)
    cur_settled = Decimal(acc["settled_balance"])
    cur_debt = Decimal(acc["debt_balance"])
    cur_frozen = Decimal(acc["frozen_balance"])
    cur_pw = Decimal(acc["pending_withdrawal"])

    settled_delta = Decimal("0")
    debt_delta = Decimal("0")
    debt_incurred = Decimal("0")

    if delta > Decimal("0"):
        if cur_debt > Decimal("0"):
            repay = min(cur_debt, delta)
            debt_delta -= repay
            rem = delta - repay
            settled_delta += rem
        else:
            settled_delta += delta
    else:
        loss = -delta
        # 已释放净结余（扣除已提现 withdrawn_total、提现中 pending_withdrawal；若 respect_frozen=True 则同时保护冻结款）
        cur_withdrawn = Decimal(acc["withdrawn_total"])
        net_settled_equity = max(Decimal("0"), cur_settled - cur_withdrawn - cur_pw)
        if respect_frozen:
            usable_settled = max(Decimal("0"), net_settled_equity - cur_frozen)
        else:
            usable_settled = net_settled_equity
        deduct_settled = min(usable_settled, loss)
        settled_delta -= deduct_settled
        shortfall = loss - deduct_settled
        if shortfall > Decimal("0"):
            debt_delta += shortfall
            debt_incurred = shortfall

    apply_account_movement(
        conn,
        entity_id=entity_id,
        currency=currency,
        decimals=decimals,
        settled_delta=settled_delta,
        debt_delta=debt_delta,
        ref_type=ref_type,
        ref_id=ref_id,
        order_id=order_id,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
    )
    return debt_incurred


def record_ledger_entry(
    conn: sqlite3.Connection,
    *,
    order_id: str | None,
    ref_id: str | None = None,
    entry_type: str,
    period: str | None = None,
    country: str = "",
    currency: str,
    decimals: int,
    store_id: str | None = None,
    merchant_id: str | None = None,
    agent_id: str | None = None,
    rider_id: str | None = None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    funds_pool: str = "PENDING",
    occurred_at: str,
    recorded_at: str,
    explanation: str = "",
    tax_breakdown: dict[str, str] | None = None,
    meta: dict | None = None,
) -> dict:
    """写入五方严格守恒的总账分录，自动校验 sum(5 deltas) == customer_cash_delta。"""
    total_5 = merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta
    if total_5 != customer_cash_delta:
        raise AppError(
            500,
            "LEDGER_IMBALANCE",
            f"5-party sum {total_5} != customer_cash_delta {customer_cash_delta}",
        )

    nxt = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM ledger_entries").fetchone()["n"]
    entry_id = f"LE_{int(nxt):06d}"
    per = resolve_open_accounting_period(
        conn, country, occurred_at, recorded_at, explicit_period=period
    )

    m_s = fmt_dec(merchant_delta, decimals)
    p_s = fmt_dec(platform_delta, decimals)
    a_s = fmt_dec(agent_delta, decimals)
    r_s = fmt_dec(rider_delta, decimals)
    t_s = fmt_dec(tax_delta, decimals)
    c_s = fmt_dec(customer_cash_delta, decimals)

    tb_json = json.dumps(tax_breakdown or {}, ensure_ascii=False)
    meta_json = json.dumps(meta or {}, ensure_ascii=False)

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, ref_id, entry_type, period, country, currency, currency_decimals,
            store_id, merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            funds_pool, occurred_at, recorded_at, explanation, tax_breakdown_json, meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id, order_id, ref_id, entry_type, per, country, currency, decimals,
            store_id, merchant_id, agent_id, rider_id,
            m_s, p_s, a_s, r_s, t_s, c_s,
            funds_pool, occurred_at, recorded_at, explanation, tb_json, meta_json,
        ),
    )
    return {
        "entry_id": entry_id,
        "order_id": order_id,
        "entry_type": entry_type,
        "period": per,
        "currency": currency,
        "merchant_id": merchant_id,
        "agent_id": agent_id,
        "rider_id": rider_id,
        "merchant_delta": m_s,
        "platform_delta": p_s,
        "agent_delta": a_s,
        "rider_delta": r_s,
        "tax_delta": t_s,
        "customer_cash_delta": c_s,
        "occurred_at": occurred_at,
        "recorded_at": recorded_at,
        "explanation": explanation,
    }


def compute_available_balance(
    settled: Decimal,
    frozen: Decimal,
    debt: Decimal,
    pending_withdrawal: Decimal,
    withdrawn_total: Decimal = Decimal("0"),
) -> Decimal:
    avail = settled - withdrawn_total - pending_withdrawal - frozen - debt
    return avail if avail > Decimal("0") else Decimal("0")


def get_account_balance(conn: sqlite3.Connection, actor_id: str, entity_id: str, query: dict[str, str]) -> dict:
    currency = (query.get("currency") or "").strip().upper()
    as_of = query.get("as_of")
    if not currency:
        raise AppError(400, "MISSING_CURRENCY", "currency query parameter is required")

    check_actor_can_view_entity(conn, actor_id, entity_id, as_of=as_of)
    decimals = infer_currency_decimals(conn, currency)

    if not as_of:
        row = conn.execute(
            "SELECT * FROM account_balances WHERE entity_id = ? AND currency = ?",
            (entity_id, currency),
        ).fetchone()
        if not row:
            zero = fmt_dec(Decimal("0"), decimals)
            return {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": None,
                "pending_balance": zero,
                "settled_balance": zero,
                "frozen_balance": zero,
                "debt_balance": zero,
                "withdrawn_total": zero,
                "pending_withdrawal": zero,
                "available_balance": zero,
            }
        decimals = int(row["currency_decimals"])
        pending = Decimal(row["pending_balance"])
        settled = Decimal(row["settled_balance"])
        frozen = Decimal(row["frozen_balance"])
        debt = Decimal(row["debt_balance"])
        withdrawn = Decimal(row["withdrawn_total"])
        pw = Decimal(row["pending_withdrawal"])
        avail = compute_available_balance(settled, frozen, debt, pw, withdrawn)
        return {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": None,
            "pending_balance": fmt_dec(pending, decimals),
            "settled_balance": fmt_dec(settled, decimals),
            "frozen_balance": fmt_dec(frozen, decimals),
            "debt_balance": fmt_dec(debt, decimals),
            "withdrawn_total": fmt_dec(withdrawn, decimals),
            "pending_withdrawal": fmt_dec(pw, decimals),
            "available_balance": fmt_dec(avail, decimals),
        }

    as_of_dt = parse_iso(as_of)
    if as_of_dt is None:
        raise AppError(400, "INVALID_TIMESTAMP", f"Invalid as_of: {as_of}")
    movs = conn.execute(
        "SELECT * FROM account_movements WHERE entity_id = ? AND currency = ? ORDER BY seq ASC",
        (entity_id, currency),
    ).fetchall()
    pending = Decimal("0")
    settled = Decimal("0")
    frozen = Decimal("0")
    debt = Decimal("0")
    withdrawn = Decimal("0")
    pw = Decimal("0")
    for m in movs:
        rec_dt = parse_iso(m["recorded_at"])
        if rec_dt and rec_dt > as_of_dt:
            continue
        decimals = int(m["currency_decimals"])
        pending += Decimal(m["pending_delta"])
        settled += Decimal(m["settled_delta"])
        frozen += Decimal(m["frozen_delta"])
        debt += Decimal(m["debt_delta"])
        withdrawn += Decimal(m["withdrawn_delta"])
        pw += Decimal(m["pending_withdrawal_delta"])

    avail = compute_available_balance(settled, frozen, debt, pw, withdrawn)
    return {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_dec(pending, decimals),
        "settled_balance": fmt_dec(settled, decimals),
        "frozen_balance": fmt_dec(frozen, decimals),
        "debt_balance": fmt_dec(debt, decimals),
        "withdrawn_total": fmt_dec(withdrawn, decimals),
        "pending_withdrawal": fmt_dec(pw, decimals),
        "available_balance": fmt_dec(avail, decimals),
    }
