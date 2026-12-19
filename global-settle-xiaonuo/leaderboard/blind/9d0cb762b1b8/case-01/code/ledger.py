# -*- coding: utf-8 -*-
"""总账记账：账户资金池变更、流水留痕、T+N 担保队列入池。"""
from __future__ import annotations

import sqlite3

import period_router
from timeutil import add_days, to_iso

PLATFORM_ENTITY = "PLATFORM"
TAX_ENTITY = "TAX_AUTHORITY"

POOL_PENDING = "pending"
POOL_SETTLED = "settled"
POOL_FROZEN = "frozen"
POOL_DEBT = "debt"

_ACCOUNT_COLUMNS = {
    POOL_PENDING: "pending_minor",
    POOL_SETTLED: "settled_minor",
    POOL_FROZEN: "frozen_minor",
    POOL_DEBT: "debt_minor",
}


def ensure_account(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    decimals: int,
    entity_type: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO accounts(entity_id, entity_type, currency, decimals) VALUES(?,?,?,?) "
        "ON CONFLICT(entity_id, currency) DO UPDATE SET "
        "entity_type = COALESCE(accounts.entity_type, excluded.entity_type)",
        (entity_id, entity_type, currency, int(decimals)),
    )


def adjust_pool(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    decimals: int,
    pool: str,
    delta: int,
    *,
    entity_type: str | None = None,
    order_id: str | None = None,
    entry_type: str | None = None,
    occurred_at: str | None = None,
    recorded_at: str | None = None,
) -> None:
    """增减某个资金池，并同步写入 as_of 回溯所需的流水。"""
    if delta == 0:
        return
    column = _ACCOUNT_COLUMNS[pool]
    ensure_account(conn, entity_id, currency, decimals, entity_type)
    conn.execute(
        f"UPDATE accounts SET {column} = {column} + ? WHERE entity_id = ? AND currency = ?",
        (int(delta), entity_id, currency),
    )
    conn.execute(
        "INSERT INTO account_postings(entity_id, currency, pool, delta_minor, order_id, entry_type, "
        "occurred_at, recorded_at) VALUES(?,?,?,?,?,?,?,?)",
        (
            entity_id,
            currency,
            pool,
            int(delta),
            order_id,
            entry_type,
            occurred_at or to_iso(_now()),
            recorded_at or to_iso(_now()),
        ),
    )


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def post_delta(
    conn: sqlite3.Connection,
    entity_id: str,
    entity_type: str | None,
    currency: str,
    decimals: int,
    delta: int,
    *,
    order_id: str | None = None,
    entry_type: str | None = None,
    occurred_at: str | None = None,
    recorded_at: str | None = None,
    funds_stage: str = "PENDING",
) -> int:
    """对已入账资金做增减（退款/罚没/扣费）。

    规则：
    - 正数入账：担保期未满进 pending，已释放进 settled；
    - 负数冲减：先扣 pending，不足再扣 settled；
    - 商家 settled 被扣穿为负数时，缺口自动转入 `debt_balance`（穿仓欠款），
      settled 归零以保证 `available_balance` 永不为负。
    返回本次新产生的穿仓欠款金额。
    """
    if delta == 0:
        return 0
    ensure_account(conn, entity_id, currency, decimals, entity_type)
    row = conn.execute(
        "SELECT pending_minor, settled_minor, debt_minor FROM accounts "
        "WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()
    pending = int(row["pending_minor"])
    settled = int(row["settled_minor"])
    debt = int(row["debt_minor"])
    new_debt = 0

    if delta > 0:
        if str(funds_stage).upper() == "RELEASED":
            adjust_pool(conn, entity_id, currency, decimals, POOL_SETTLED, delta,
                        entity_type=entity_type, order_id=order_id, entry_type=entry_type,
                        occurred_at=occurred_at, recorded_at=recorded_at)
        else:
            adjust_pool(conn, entity_id, currency, decimals, POOL_PENDING, delta,
                        entity_type=entity_type, order_id=order_id, entry_type=entry_type,
                        occurred_at=occurred_at, recorded_at=recorded_at)
        return 0

    need = -delta
    from_pending = min(pending, need)
    if from_pending > 0:
        adjust_pool(conn, entity_id, currency, decimals, POOL_PENDING, -from_pending,
                    entity_type=entity_type, order_id=order_id, entry_type=entry_type,
                    occurred_at=occurred_at, recorded_at=recorded_at)
        need -= from_pending
    if need <= 0:
        return 0

    from_settled = min(settled, need) if settled > 0 else 0
    if from_settled > 0:
        adjust_pool(conn, entity_id, currency, decimals, POOL_SETTLED, -from_settled,
                    entity_type=entity_type, order_id=order_id, entry_type=entry_type,
                    occurred_at=occurred_at, recorded_at=recorded_at)
        need -= from_settled
    if need <= 0:
        return 0

    if str(entity_type or "").upper() == "MERCHANT":
        adjust_pool(conn, entity_id, currency, decimals, POOL_DEBT, need,
                    entity_type=entity_type, order_id=order_id, entry_type=entry_type,
                    occurred_at=occurred_at, recorded_at=recorded_at)
        conn.execute(
            "INSERT INTO debt_ledger(entity_id, currency, delta_minor, reason, ref_id, recorded_at) "
            "VALUES(?,?,?,?,?,?)",
            (entity_id, currency, need, entry_type, order_id, recorded_at or to_iso(_now())),
        )
        new_debt = need
    else:
        # 非商家主体允许在已结算池中挂负（平台/代理/税局内部科目）
        adjust_pool(conn, entity_id, currency, decimals, POOL_SETTLED, -need,
                    entity_type=entity_type, order_id=order_id, entry_type=entry_type,
                    occurred_at=occurred_at, recorded_at=recorded_at)
    return new_debt


def insert_ledger_entry(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    entry_type: str,
    period: str,
    currency: str,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    splits,
    occurred_at: str,
    recorded_at: str,
    explanation: str,
    country: str | None = None,
) -> int:
    # 已关账期间禁止落账：自动顺延到最早可用未关账月份
    resolved = period_router.resolve_period(conn, country, period, recorded_at)
    cur = conn.execute(
        "INSERT INTO ledger_entries(order_id, entry_type, period, currency, merchant_id, agent_id, rider_id, "
        "merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta, "
        "occurred_at, recorded_at, explanation, country, natural_period) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            order_id,
            entry_type,
            resolved,
            currency,
            merchant_id,
            agent_id,
            rider_id,
            splits.merchant_net,
            splits.platform_net,
            splits.agent_net,
            splits.rider_net,
            splits.tax_amount,
            splits.customer_paid,
            occurred_at,
            recorded_at,
            explanation,
            country,
            period,
        ),
    )
    return int(cur.lastrowid)


def enqueue_settlement_items(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    country: str,
    currency: str,
    decimals: int,
    delay_days: int,
    occurred_at: str,
    entries: list[tuple[str, str, int]],
) -> None:
    """把五方分账中非零科目挂入 T+N 担保待结算池。"""
    due = to_iso(add_days(_parse(occurred_at), delay_days))
    for entity_id, entity_type, amount in entries:
        if amount == 0:
            continue
        conn.execute(
            "INSERT INTO settlement_items(order_id, entity_id, entity_type, country, currency, decimals, "
            "amount_minor, due_at, occurred_at, released) VALUES(?,?,?,?,?,?,?,?,?,0)",
            (order_id, entity_id, entity_type, country, currency, int(decimals), int(amount), due, occurred_at),
        )


def _parse(iso: str):
    from timeutil import parse_iso

    return parse_iso(iso)


def settlement_entries(splits, merchant_id: str | None, agent_id: str | None, rider_id: str | None):
    """五方科目 → (实体, 实体类型, 金额) 列表。"""
    return [
        (merchant_id, "MERCHANT", splits.merchant_net),
        (PLATFORM_ENTITY, "PLATFORM", splits.platform_net),
        (agent_id, "AGENT", splits.agent_net),
        (rider_id, "RIDER", splits.rider_net),
        (TAX_ENTITY, "TAX", splits.tax_amount),
    ]


def apply_settlement(conn: sqlite3.Connection, *, order_id, country, currency, decimals, delay_days,
                     splits, merchant_id, agent_id, rider_id, occurred_at, recorded_at,
                     entry_type, period, explanation) -> int:
    """一次完单/取消结清的统一落地：总账 + 账户 pending + T+N 队列。"""
    items = [
        (entity_id, entity_type, amount)
        for entity_id, entity_type, amount in settlement_entries(splits, merchant_id, agent_id, rider_id)
        if entity_id and amount != 0
    ]
    entry_id = insert_ledger_entry(
        conn,
        order_id=order_id,
        entry_type=entry_type,
        period=period,
        currency=currency,
        merchant_id=merchant_id,
        agent_id=agent_id,
        rider_id=rider_id,
        splits=splits,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=explanation,
        country=country,
    )
    for entity_id, entity_type, amount in items:
        adjust_pool(
            conn,
            entity_id,
            currency,
            decimals,
            POOL_PENDING,
            amount,
            entity_type=entity_type,
            order_id=order_id,
            entry_type=entry_type,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )
    enqueue_settlement_items(
        conn,
        order_id=order_id,
        country=country,
        currency=currency,
        decimals=decimals,
        delay_days=delay_days,
        occurred_at=occurred_at,
        entries=items,
    )
    return entry_id
