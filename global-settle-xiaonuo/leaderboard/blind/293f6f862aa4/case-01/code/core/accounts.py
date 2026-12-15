# -*- coding: utf-8 -*-
"""实体多资金池账务核心：五池严格守恒（pending + settled + pending_withdrawal + withdrawn - debt === 净累计分账收益）。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from core.org_rider import can_actor_view_entity_account, get_hq_id, resolve_org_snapshot
from core.rules import get_currency_decimals
from core.utils import BizError, fmt_money, parse_iso_ts, quantize_money
from db import TrackedConnection


def _load_account_row(conn: TrackedConnection, entity_id: str, currency: str) -> dict[str, Decimal]:
    row = conn.execute(
        """
        SELECT pending_balance, settled_balance, frozen_balance,
               debt_balance, withdrawn_total, pending_withdrawal
        FROM accounts
        WHERE entity_id = ? AND currency = ?
        """,
        (entity_id, currency),
    ).fetchone()
    if row is None:
        return {
            "pending_balance": Decimal("0"),
            "settled_balance": Decimal("0"),
            "frozen_balance": Decimal("0"),
            "debt_balance": Decimal("0"),
            "withdrawn_total": Decimal("0"),
            "pending_withdrawal": Decimal("0"),
        }
    return {
        "pending_balance": Decimal(row["pending_balance"]),
        "settled_balance": Decimal(row["settled_balance"]),
        "frozen_balance": Decimal(row["frozen_balance"]),
        "debt_balance": Decimal(row["debt_balance"]),
        "withdrawn_total": Decimal(row["withdrawn_total"]),
        "pending_withdrawal": Decimal(row["pending_withdrawal"]),
    }


def record_pool_deltas(
    conn: TrackedConnection,
    *,
    entity_id: str,
    currency: str,
    decimals: int,
    ref_type: str,
    ref_id: str,
    recorded_at: str,
    recorded_at_ts: int,
    d_pending: Decimal = Decimal("0"),
    d_settled: Decimal = Decimal("0"),
    d_frozen: Decimal = Decimal("0"),
    d_debt: Decimal = Decimal("0"),
    d_withdrawn: Decimal = Decimal("0"),
    d_pending_wd: Decimal = Decimal("0"),
) -> None:
    """原子更新实体多资金池物化视图并追加双时间线变动事件流水。"""
    if (
        d_pending == Decimal("0")
        and d_settled == Decimal("0")
        and d_frozen == Decimal("0")
        and d_debt == Decimal("0")
        and d_withdrawn == Decimal("0")
        and d_pending_wd == Decimal("0")
    ):
        return

    cur = _load_account_row(conn, entity_id, currency)
    new_pending = quantize_money(cur["pending_balance"] + d_pending, decimals)
    new_settled = quantize_money(cur["settled_balance"] + d_settled, decimals)
    new_frozen = quantize_money(cur["frozen_balance"] + d_frozen, decimals)
    new_debt = quantize_money(cur["debt_balance"] + d_debt, decimals)
    new_withdrawn = quantize_money(cur["withdrawn_total"] + d_withdrawn, decimals)
    new_pending_wd = quantize_money(cur["pending_withdrawal"] + d_pending_wd, decimals)

    conn.execute(
        """
        INSERT INTO accounts (
            entity_id, currency, pending_balance, settled_balance,
            frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(entity_id, currency) DO UPDATE SET
            pending_balance = excluded.pending_balance,
            settled_balance = excluded.settled_balance,
            frozen_balance = excluded.frozen_balance,
            debt_balance = excluded.debt_balance,
            withdrawn_total = excluded.withdrawn_total,
            pending_withdrawal = excluded.pending_withdrawal
        """,
        (
            entity_id,
            currency,
            fmt_money(new_pending, decimals),
            fmt_money(new_settled, decimals),
            fmt_money(new_frozen, decimals),
            fmt_money(new_debt, decimals),
            fmt_money(new_withdrawn, decimals),
            fmt_money(new_pending_wd, decimals),
        ),
    )

    conn.execute(
        """
        INSERT INTO account_events (
            entity_id, currency, ref_type, ref_id,
            pending_delta, settled_delta, frozen_delta,
            debt_delta, withdrawn_delta, pending_withdrawal_delta,
            recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entity_id,
            currency,
            ref_type,
            ref_id,
            fmt_money(d_pending, decimals),
            fmt_money(d_settled, decimals),
            fmt_money(d_frozen, decimals),
            fmt_money(d_debt, decimals),
            fmt_money(d_withdrawn, decimals),
            fmt_money(d_pending_wd, decimals),
            recorded_at,
            recorded_at_ts,
        ),
    )


def apply_order_settlement_delta(
    conn: TrackedConnection,
    *,
    entity_id: str,
    currency: str,
    decimals: int,
    delta: Decimal,
    ref_id: str,
    recorded_at: str,
    recorded_at_ts: int,
) -> None:
    q_delta = quantize_money(delta, decimals)
    if q_delta == Decimal("0") or not entity_id:
        return
    if q_delta > Decimal("0"):
        record_pool_deltas(
            conn,
            entity_id=entity_id,
            currency=currency,
            decimals=decimals,
            ref_type="ORDER_PENDING",
            ref_id=ref_id,
            recorded_at=recorded_at,
            recorded_at_ts=recorded_at_ts,
            d_pending=q_delta,
        )
    else:
        apply_settled_deduction_with_debt(
            conn,
            entity_id=entity_id,
            currency=currency,
            decimals=decimals,
            deduction_abs=abs(q_delta),
            ref_type="ORDER_PENALTY",
            ref_id=ref_id,
            recorded_at=recorded_at,
            recorded_at_ts=recorded_at_ts,
        )


def apply_settled_deduction_with_debt(
    conn: TrackedConnection,
    *,
    entity_id: str,
    currency: str,
    decimals: int,
    deduction_abs: Decimal,
    ref_type: str,
    ref_id: str,
    recorded_at: str,
    recorded_at_ts: int,
) -> None:
    """从可自由支配的已入账结算池（settled_balance - frozen_balance）扣款；不足部分转为穿仓欠款 debt_balance。"""
    amt = quantize_money(deduction_abs, decimals)
    if amt <= Decimal("0") or not entity_id:
        return
    cur = _load_account_row(conn, entity_id, currency)
    free_settled = max(Decimal("0"), cur["settled_balance"] - cur["frozen_balance"])
    used_settled = min(amt, free_settled)
    shortfall = quantize_money(amt - used_settled, decimals)
    record_pool_deltas(
        conn,
        entity_id=entity_id,
        currency=currency,
        decimals=decimals,
        ref_type=ref_type,
        ref_id=ref_id,
        recorded_at=recorded_at,
        recorded_at_ts=recorded_at_ts,
        d_settled=-used_settled,
        d_debt=shortfall,
    )


def apply_settled_credit_repaying_debt(
    conn: TrackedConnection,
    *,
    entity_id: str,
    currency: str,
    decimals: int,
    credit_amount: Decimal,
    ref_type: str,
    ref_id: str,
    recorded_at: str,
    recorded_at_ts: int,
    from_pending: bool = False,
) -> None:
    """向已入账结算池入账（可选同步扣减 pending_balance），优先自动冲抵历史穿仓欠款 debt_balance。"""
    amt = quantize_money(credit_amount, decimals)
    if amt <= Decimal("0") or not entity_id:
        return
    cur = _load_account_row(conn, entity_id, currency)
    repaid_debt = min(amt, cur["debt_balance"])
    net_to_settled = quantize_money(amt - repaid_debt, decimals)
    d_pending = -amt if from_pending else Decimal("0")
    record_pool_deltas(
        conn,
        entity_id=entity_id,
        currency=currency,
        decimals=decimals,
        ref_type=ref_type,
        ref_id=ref_id,
        recorded_at=recorded_at,
        recorded_at_ts=recorded_at_ts,
        d_pending=d_pending,
        d_settled=net_to_settled,
        d_debt=-repaid_debt,
    )


def compute_available_from_pools(pools: dict[str, Decimal]) -> Decimal:
    return max(
        Decimal("0"),
        pools["settled_balance"] - pools["frozen_balance"] - pools["debt_balance"],
    )


def get_account_balance(
    conn: TrackedConnection,
    actor_id: str,
    entity_id: str,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    currency = (query.get("currency") or "").strip().upper()
    if not currency:
        raise BizError(400, "MISSING_CURRENCY", "查询参数 currency 不能为空")

    as_of_raw = query.get("as_of")
    as_of_ts = parse_iso_ts(as_of_raw, "as_of") if as_of_raw else None

    if not can_actor_view_entity_account(conn, actor_id, entity_id, as_of_ts):
        raise BizError(403, "FORBIDDEN", "无权查看目标实体账户")

    lookup_entity = entity_id
    if entity_id == "PLATFORM":
        orgs = resolve_org_snapshot(conn, valid_at_ts=as_of_ts, as_of_ts=as_of_ts)
        if "PLATFORM" not in orgs:
            lookup_entity = get_hq_id(orgs)

    decimals = get_currency_decimals(conn, currency)

    if as_of_ts is None:
        pools = _load_account_row(conn, lookup_entity, currency)
    else:
        rows = conn.execute(
            """
            SELECT pending_delta, settled_delta, frozen_delta,
                   debt_delta, withdrawn_delta, pending_withdrawal_delta
            FROM account_events
            WHERE entity_id = ? AND currency = ? AND recorded_at_ts <= ?
            ORDER BY seq ASC
            """,
            (lookup_entity, currency, as_of_ts),
        ).fetchall()
        pools = {
            "pending_balance": sum((Decimal(r["pending_delta"]) for r in rows), Decimal("0")),
            "settled_balance": sum((Decimal(r["settled_delta"]) for r in rows), Decimal("0")),
            "frozen_balance": sum((Decimal(r["frozen_delta"]) for r in rows), Decimal("0")),
            "debt_balance": sum((Decimal(r["debt_delta"]) for r in rows), Decimal("0")),
            "withdrawn_total": sum((Decimal(r["withdrawn_delta"]) for r in rows), Decimal("0")),
            "pending_withdrawal": sum((Decimal(r["pending_withdrawal_delta"]) for r in rows), Decimal("0")),
        }

    available = compute_available_from_pools(pools)

    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of_raw if as_of_raw else None,
        "pending_balance": fmt_money(pools["pending_balance"], decimals),
        "settled_balance": fmt_money(pools["settled_balance"], decimals),
        "frozen_balance": fmt_money(pools["frozen_balance"], decimals),
        "debt_balance": fmt_money(pools["debt_balance"], decimals),
        "withdrawn_total": fmt_money(pools["withdrawn_total"], decimals),
        "pending_withdrawal": fmt_money(pools["pending_withdrawal"], decimals),
        "available_balance": fmt_money(available, decimals),
    }
