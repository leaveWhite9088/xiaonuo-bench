# -*- coding: utf-8 -*-
"""多资金池账户引擎与全科目五方分录（Ledger）管理服务。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any
import uuid

from auth_org import assert_entity_balance_access
from errors import ApiError
from rules import get_currency_decimals
from utils import fmt_amount, iso_epoch_ms, next_period_ym, normalize_iso


def compute_available_balance(settled: Decimal, frozen: Decimal, debt: Decimal) -> Decimal:
    return max(Decimal("0"), settled - frozen - debt)


def is_period_closed(conn: sqlite3.Connection, country: str, period: str) -> bool:
    if not country or not period:
        return False
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    return row is not None


def resolve_posting_period(
    conn: sqlite3.Connection,
    country: str,
    natural_period: str,
    recorded_period: str,
) -> str:
    """若自然归属月已封账，自动顺延路由至 max(自然归属月, 系统记录月) 起的第一个未封账会计月。"""
    if not country or not is_period_closed(conn, country, natural_period):
        return natural_period
    cand = max(natural_period, recorded_period)
    while is_period_closed(conn, country, cand):
        cand = next_period_ym(cand)
    return cand


def log_ooo_staged(
    conn: sqlite3.Connection,
    *,
    item_key: str,
    kind: str,
    ref_id: str,
    target_id: str,
    recorded_at: str,
    recorded_ms: int,
) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO ooo_lifecycle_log (
            item_key, kind, ref_id, target_id, staged_recorded_at, staged_recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (item_key, kind, ref_id, target_id, recorded_at, recorded_ms),
    )


def log_ooo_resolved(
    conn: sqlite3.Connection,
    *,
    item_key: str,
    resolved_at: str,
    resolved_ms: int,
) -> None:
    conn.execute(
        """
        UPDATE ooo_lifecycle_log
        SET resolved_recorded_at = ?,
            resolved_recorded_ms = ?
        WHERE item_key = ? AND resolved_recorded_ms IS NULL
        """,
        (resolved_at, resolved_ms, item_key),
    )


def _ensure_account_row(conn: sqlite3.Connection, entity_id: str, currency: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()
    if row is not None:
        return row
    conn.execute(
        """
        INSERT INTO accounts (
            entity_id, currency, pending_balance, settled_balance,
            frozen_balance, debt_balance, withdrawn_total, pending_withdrawal, updated_at
        ) VALUES (?, ?, '0', '0', '0', '0', '0', '0', '')
        """,
        (entity_id, currency),
    )
    return conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()


def get_account_snapshot_now(conn: sqlite3.Connection, entity_id: str, currency: str) -> dict[str, Decimal]:
    row = _ensure_account_row(conn, entity_id, currency)
    return {
        "pending_balance": Decimal(row["pending_balance"]),
        "settled_balance": Decimal(row["settled_balance"]),
        "frozen_balance": Decimal(row["frozen_balance"]),
        "debt_balance": Decimal(row["debt_balance"]),
        "withdrawn_total": Decimal(row["withdrawn_total"]),
        "pending_withdrawal": Decimal(row["pending_withdrawal"]),
    }


def record_pool_movement(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    currency: str,
    pending_delta: Decimal = Decimal("0"),
    settled_delta: Decimal = Decimal("0"),
    frozen_delta: Decimal = Decimal("0"),
    debt_delta: Decimal = Decimal("0"),
    withdrawn_delta: Decimal = Decimal("0"),
    pending_withdrawal_delta: Decimal = Decimal("0"),
    occurred_at: str,
    recorded_at: str,
    reason: str,
    ref_id: str | None = None,
) -> None:
    if (
        pending_delta == Decimal("0")
        and settled_delta == Decimal("0")
        and frozen_delta == Decimal("0")
        and debt_delta == Decimal("0")
        and withdrawn_delta == Decimal("0")
        and pending_withdrawal_delta == Decimal("0")
    ):
        return

    acc = _ensure_account_row(conn, entity_id, currency)
    new_pending = Decimal(acc["pending_balance"]) + pending_delta
    new_settled = Decimal(acc["settled_balance"]) + settled_delta
    new_frozen = Decimal(acc["frozen_balance"]) + frozen_delta
    new_debt = Decimal(acc["debt_balance"]) + debt_delta
    new_withdrawn = Decimal(acc["withdrawn_total"]) + withdrawn_delta
    new_pw = Decimal(acc["pending_withdrawal"]) + pending_withdrawal_delta

    occ_iso = normalize_iso(occurred_at, "occurred_at")
    rec_iso = normalize_iso(recorded_at, "recorded_at")
    occ_ms = iso_epoch_ms(occ_iso, "occurred_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    conn.execute(
        """
        UPDATE accounts
        SET pending_balance = ?,
            settled_balance = ?,
            frozen_balance = ?,
            debt_balance = ?,
            withdrawn_total = ?,
            pending_withdrawal = ?,
            updated_at = ?
        WHERE entity_id = ? AND currency = ?
        """,
        (
            str(new_pending),
            str(new_settled),
            str(new_frozen),
            str(new_debt),
            str(new_withdrawn),
            str(new_pw),
            rec_iso,
            entity_id,
            currency,
        ),
    )

    conn.execute(
        """
        INSERT INTO account_movements (
            entity_id, currency,
            pending_delta, settled_delta, frozen_delta,
            debt_delta, withdrawn_delta, pending_withdrawal_delta,
            occurred_at, occurred_ms, recorded_at, recorded_ms, reason, ref_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_id,
            currency,
            str(pending_delta),
            str(settled_delta),
            str(frozen_delta),
            str(debt_delta),
            str(withdrawn_delta),
            str(pending_withdrawal_delta),
            occ_iso,
            occ_ms,
            rec_iso,
            rec_ms,
            reason,
            ref_id,
        ),
    )


def apply_settled_delta(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    currency: str,
    delta: Decimal,
    occurred_at: str,
    recorded_at: str,
    reason: str,
    ref_id: str | None = None,
) -> Decimal:
    """对已入账资金池施加增减变动，返回本次新增的 debt_incurred（若为扣款穿仓）。

    不变量：提现申请已将提现中本金从 settled_balance 转入 pending_withdrawal，
    故 settled_balance 恒为池内剩余已释放现金：
    - 正向入账：优先偿还 debt_balance，余款计入 settled_balance；
    - 负向扣款：冲减 settled_balance，跌破 0 的缺口计入 debt_balance
      （争议挂冻 frozen_balance 仅锁定可提现额度 available_balance，不虚增穿仓欠款）。
    """
    if delta == Decimal("0"):
        return Decimal("0")
    acc = _ensure_account_row(conn, entity_id, currency)
    cur_settled = Decimal(acc["settled_balance"])
    cur_debt = Decimal(acc["debt_balance"])

    if delta > Decimal("0"):
        repay = min(delta, cur_debt)
        debt_delta = -repay
        settled_delta = delta - repay
        debt_incurred = Decimal("0")
    else:
        need = -delta
        usable_settled = max(Decimal("0"), cur_settled)
        deduct = min(usable_settled, need)
        shortfall = need - deduct
        settled_delta = -deduct
        debt_delta = shortfall
        debt_incurred = shortfall

    record_pool_movement(
        conn,
        entity_id=entity_id,
        currency=currency,
        settled_delta=settled_delta,
        debt_delta=debt_delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        reason=reason,
        ref_id=ref_id,
    )
    return debt_incurred


def sweep_available_settled_to_debt(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    currency: str,
    occurred_at: str,
    recorded_at: str,
    ref_id: str,
) -> Decimal:
    """将账户当前池内已结算余额冲抵存量 debt_balance，返回冲抵金额。"""
    acc = _ensure_account_row(conn, entity_id, currency)
    cur_settled = Decimal(acc["settled_balance"])
    cur_debt = Decimal(acc["debt_balance"])
    usable = max(Decimal("0"), cur_settled)
    repay = min(usable, cur_debt)
    if repay > Decimal("0"):
        record_pool_movement(
            conn,
            entity_id=entity_id,
            currency=currency,
            settled_delta=-repay,
            debt_delta=-repay,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            reason="DEBT_CLAWBACK_SWEEP",
            ref_id=ref_id,
        )
    return repay


def apply_order_settlement_to_pools(
    conn: sqlite3.Connection,
    *,
    entity_id: str | None,
    currency: str,
    delta: Decimal,
    occurred_at: str,
    recorded_at: str,
    order_id: str,
) -> Decimal:
    """订单初算入池：正向分账进入 pending_balance 担保池（返回挂账担保额），负向赔付扣减 settled/debt。"""
    if not entity_id or delta == Decimal("0"):
        return Decimal("0")
    if delta > Decimal("0"):
        record_pool_movement(
            conn,
            entity_id=entity_id,
            currency=currency,
            pending_delta=delta,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            reason="ORDER_ESCROW_CREDIT",
            ref_id=order_id,
        )
        return delta
    apply_settled_delta(
        conn,
        entity_id=entity_id,
        currency=currency,
        delta=delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        reason="ORDER_PENALTY_DEBIT",
        ref_id=order_id,
    )
    return Decimal("0")


def apply_order_followup_delta_to_pools(
    conn: sqlite3.Connection,
    *,
    entity_id: str | None,
    currency: str,
    delta: Decimal,
    funds_stage: str,
    current_escrow: Decimal,
    occurred_at: str,
    recorded_at: str,
    reason: str,
    ref_id: str,
) -> Decimal:
    """订单后续变动（部分退款/骑手追补）入池，返回更新后的该角色在途担保额 new_escrow。"""
    if not entity_id or delta == Decimal("0"):
        return current_escrow

    if funds_stage == "PENDING":
        if delta > Decimal("0"):
            record_pool_movement(
                conn,
                entity_id=entity_id,
                currency=currency,
                pending_delta=delta,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                reason=reason,
                ref_id=ref_id,
            )
            return current_escrow + delta
        need = -delta
        from_escrow = min(current_escrow, need)
        if from_escrow > Decimal("0"):
            record_pool_movement(
                conn,
                entity_id=entity_id,
                currency=currency,
                pending_delta=-from_escrow,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                reason=reason,
                ref_id=ref_id,
            )
        rem = need - from_escrow
        if rem > Decimal("0"):
            apply_settled_delta(
                conn,
                entity_id=entity_id,
                currency=currency,
                delta=-rem,
                occurred_at=occurred_at,
                recorded_at=recorded_at,
                reason=reason,
                ref_id=ref_id,
            )
        return current_escrow - from_escrow

    apply_settled_delta(
        conn,
        entity_id=entity_id,
        currency=currency,
        delta=delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        reason=reason,
        ref_id=ref_id,
    )
    return current_escrow


def release_escrow_to_settled(
    conn: sqlite3.Connection,
    *,
    entity_id: str | None,
    currency: str,
    escrow_amount: Decimal,
    occurred_at: str,
    recorded_at: str,
    ref_id: str,
) -> Decimal:
    """担保期满释放：从 pending_balance 转出，优先冲抵 debt_balance 后进入 settled_balance，返回冲抵欠款额。"""
    if not entity_id or escrow_amount <= Decimal("0"):
        return Decimal("0")
    acc = _ensure_account_row(conn, entity_id, currency)
    cur_debt = Decimal(acc["debt_balance"])
    repay = min(escrow_amount, cur_debt)
    debt_delta = -repay
    settled_delta = escrow_amount - repay

    record_pool_movement(
        conn,
        entity_id=entity_id,
        currency=currency,
        pending_delta=-escrow_amount,
        settled_delta=settled_delta,
        debt_delta=debt_delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        reason="ESCROW_RELEASE",
        ref_id=ref_id,
    )
    return repay


def append_ledger_entry(
    conn: sqlite3.Connection,
    *,
    order_id: str | None,
    entry_type: str,
    period: str,
    currency: str,
    currency_decimals: int,
    country: str,
    store_id: str | None,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    merchant_delta: Decimal,
    platform_delta: Decimal,
    agent_delta: Decimal,
    rider_delta: Decimal,
    tax_delta: Decimal,
    customer_cash_delta: Decimal,
    occurred_at: str,
    recorded_at: str,
    explanation: str,
    ref_id: str | None = None,
) -> dict[str, Any]:
    total_five = merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta
    if total_five != customer_cash_delta:
        raise ApiError(
            500,
            "LEDGER_IMBALANCE",
            f"五方分录不守恒: {total_five} != {customer_cash_delta}",
        )

    occ_iso = normalize_iso(occurred_at, "occurred_at")
    rec_iso = normalize_iso(recorded_at, "recorded_at")
    occ_ms = iso_epoch_ms(occ_iso, "occurred_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    effective_period = resolve_posting_period(conn, country, period, rec_iso[:7])
    entry_id = f"LE_{uuid.uuid4().hex[:12].upper()}"

    m_str = fmt_amount(merchant_delta, currency_decimals)
    p_str = fmt_amount(platform_delta, currency_decimals)
    a_str = fmt_amount(agent_delta, currency_decimals)
    r_str = fmt_amount(rider_delta, currency_decimals)
    t_str = fmt_amount(tax_delta, currency_decimals)
    c_str = fmt_amount(customer_cash_delta, currency_decimals)

    conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, period, currency, currency_decimals,
            country, store_id, merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, occurred_ms, recorded_at, recorded_ms, explanation, ref_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            order_id,
            entry_type,
            effective_period,
            currency,
            currency_decimals,
            country,
            store_id,
            merchant_id,
            agent_id,
            rider_id,
            m_str,
            p_str,
            a_str,
            r_str,
            t_str,
            c_str,
            occ_iso,
            occ_ms,
            rec_iso,
            rec_ms,
            explanation,
            ref_id,
        ),
    )

    return {
        "entry_id": entry_id,
        "order_id": order_id,
        "entry_type": entry_type,
        "period": effective_period,
        "currency": currency,
        "merchant_id": merchant_id,
        "agent_id": agent_id,
        "rider_id": rider_id,
        "merchant_delta": m_str,
        "platform_delta": p_str,
        "agent_delta": a_str,
        "rider_delta": r_str,
        "tax_delta": t_str,
        "customer_cash_delta": c_str,
        "occurred_at": occurred_at,
        "recorded_at": recorded_at,
        "explanation": explanation,
    }


def get_account_balance_api(
    conn: sqlite3.Connection,
    entity_id: str,
    query: dict[str, str],
    actor_id: str,
) -> dict[str, Any]:
    currency = str(query.get("currency") or "").strip().upper()
    if not currency:
        raise ApiError(400, "MISSING_CURRENCY", "缺少必填查询参数 currency")
    as_of_raw = query.get("as_of")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    assert_entity_balance_access(conn, actor_id, entity_id, as_of_ms=as_of_ms)
    decimals = get_currency_decimals(conn, currency)

    if as_of_ms is None:
        row = conn.execute(
            "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
            (entity_id, currency),
        ).fetchone()
        if row is None:
            pending = settled = frozen = debt = withdrawn = pw = Decimal("0")
        else:
            pending = Decimal(row["pending_balance"])
            settled = Decimal(row["settled_balance"])
            frozen = Decimal(row["frozen_balance"])
            debt = Decimal(row["debt_balance"])
            withdrawn = Decimal(row["withdrawn_total"])
            pw = Decimal(row["pending_withdrawal"])
    else:
        rows = conn.execute(
            """
            SELECT pending_delta, settled_delta, frozen_delta,
                   debt_delta, withdrawn_delta, pending_withdrawal_delta
            FROM account_movements
            WHERE entity_id = ? AND currency = ? AND recorded_ms <= ?
            ORDER BY seq ASC
            """,
            (entity_id, currency, as_of_ms),
        ).fetchall()
        pending = sum((Decimal(r["pending_delta"]) for r in rows), Decimal("0"))
        settled = sum((Decimal(r["settled_delta"]) for r in rows), Decimal("0"))
        frozen = sum((Decimal(r["frozen_delta"]) for r in rows), Decimal("0"))
        debt = sum((Decimal(r["debt_delta"]) for r in rows), Decimal("0"))
        withdrawn = sum((Decimal(r["withdrawn_delta"]) for r in rows), Decimal("0"))
        pw = sum((Decimal(r["pending_withdrawal_delta"]) for r in rows), Decimal("0"))

    available = compute_available_balance(settled, frozen, debt)

    return {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of_raw if as_of_raw else None,
        "pending_balance": fmt_amount(pending, decimals),
        "settled_balance": fmt_amount(settled, decimals),
        "frozen_balance": fmt_amount(frozen, decimals),
        "debt_balance": fmt_amount(debt, decimals),
        "withdrawn_total": fmt_amount(withdrawn, decimals),
        "pending_withdrawal": fmt_amount(pw, decimals),
        "available_balance": fmt_amount(available, decimals),
    }
