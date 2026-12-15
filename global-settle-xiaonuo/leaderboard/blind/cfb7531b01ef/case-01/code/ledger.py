# -*- coding: utf-8 -*-
"""五方总账（内置已关账期间自动顺延路由）、统一多资金池状态机、T+N 释放与双时间线余额查询。"""
from __future__ import annotations

from decimal import Decimal
import sqlite3
from typing import Any

from db import check_stage_fault
from money import ZERO, fmt_money, month_period, norm_ts
from orgs import is_actor_allowed_for_entity
from periods import resolve_open_period
from rules import get_currency_decimals


def _next_entry_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM ledger_entries").fetchone()
    seq = int(row["mx"]) + 1
    return f"LE_{seq:06d}"


def _infer_country_for_ledger(
    conn: sqlite3.Connection,
    country: str | None,
    order_id: str | None,
    currency: str,
) -> str | None:
    if country:
        return country.strip().upper()
    if order_id:
        row = conn.execute("SELECT country FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if row is not None and row["country"]:
            return row["country"]
    row = conn.execute(
        "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
        (currency.upper(),),
    ).fetchone()
    return row["country"] if row is not None else None


def record_ledger_entry(
    conn: sqlite3.Connection,
    *,
    order_id: str | None,
    entry_type: str,
    period: str,
    currency: str,
    decimals: int,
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
    store_id: str | None = None,
    comm_platform_delta: Decimal = ZERO,
    comm_agent_delta: Decimal = ZERO,
    country: str | None = None,
    source_period: str | None = None,
) -> str:
    """写入一条严格五方守恒的总账分录；若自然归属月已关账，自动路由至首个未关账月。"""
    five_sum = merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta
    if five_sum != customer_cash_delta:
        raise AssertionError(
            f"Ledger entry conservation error: 5-sum={five_sum} != customer_cash={customer_cash_delta}"
        )
    cc = _infer_country_for_ledger(conn, country, order_id, currency)
    rec_period = month_period(recorded_at)
    effective_period = resolve_open_period(conn, cc, period, rec_period)
    src_period = source_period or period

    entry_id = _next_entry_id(conn)
    conn.execute(
        """
        INSERT INTO ledger_entries(
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id, store_id, country, source_period,
            merchant_delta, platform_delta, agent_delta, rider_delta,
            tax_delta, customer_cash_delta,
            comm_platform_delta, comm_agent_delta,
            occurred_at, recorded_at, explanation
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            order_id,
            entry_type,
            effective_period,
            currency,
            merchant_id,
            agent_id,
            rider_id,
            store_id,
            cc,
            src_period,
            fmt_money(merchant_delta, decimals),
            fmt_money(platform_delta, decimals),
            fmt_money(agent_delta, decimals),
            fmt_money(rider_delta, decimals),
            fmt_money(tax_delta, decimals),
            fmt_money(customer_cash_delta, decimals),
            fmt_money(comm_platform_delta, decimals),
            fmt_money(comm_agent_delta, decimals),
            occurred_at,
            recorded_at,
            explanation,
        ),
    )
    return entry_id


def _derive_pools(bals: dict[str, Decimal]) -> None:
    """由基础累计池推导 settled_balance 与 debt_balance，保证账务代数恒等式。"""
    raw_settled = bals["RAW_SETTLED"]
    net_after_wd = raw_settled - bals["WITHDRAWN"] - bals["PENDING_WITHDRAWAL"]
    bals["SETTLED"] = max(ZERO, raw_settled)
    bals["DEBT"] = max(ZERO, -net_after_wd)


def compute_available(bals: dict[str, Decimal]) -> Decimal:
    net_after_wd = bals["RAW_SETTLED"] - bals["WITHDRAWN"] - bals["PENDING_WITHDRAWAL"]
    return max(ZERO, net_after_wd - bals["FROZEN"])


def ensure_balance_row(conn: sqlite3.Connection, entity_id: str, currency: str) -> dict[str, Decimal]:
    row = conn.execute(
        """
        SELECT pending_balance, settled_balance, frozen_balance, debt_balance,
               withdrawn_total, pending_withdrawal, raw_settled_balance
        FROM account_balances
        WHERE entity_id = ? AND currency = ?
        """,
        (entity_id, currency),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO account_balances(
                entity_id, currency, pending_balance, settled_balance,
                frozen_balance, debt_balance, withdrawn_total, pending_withdrawal,
                raw_settled_balance
            ) VALUES (?, ?, '0', '0', '0', '0', '0', '0', '0')
            """,
            (entity_id, currency),
        )
        return {
            "PENDING": ZERO,
            "RAW_SETTLED": ZERO,
            "SETTLED": ZERO,
            "FROZEN": ZERO,
            "DEBT": ZERO,
            "WITHDRAWN": ZERO,
            "PENDING_WITHDRAWAL": ZERO,
        }
    raw_s = (
        Decimal(row["raw_settled_balance"])
        if row["raw_settled_balance"] is not None
        else (Decimal(row["settled_balance"]) - Decimal(row["debt_balance"]))
    )
    bals = {
        "PENDING": Decimal(row["pending_balance"]),
        "RAW_SETTLED": raw_s,
        "SETTLED": Decimal(row["settled_balance"]),
        "FROZEN": Decimal(row["frozen_balance"]),
        "DEBT": Decimal(row["debt_balance"]),
        "WITHDRAWN": Decimal(row["withdrawn_total"]),
        "PENDING_WITHDRAWAL": Decimal(row["pending_withdrawal"]),
    }
    _derive_pools(bals)
    return bals


def _save_balance_row(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    bals: dict[str, Decimal],
    decimals: int,
) -> None:
    _derive_pools(bals)
    conn.execute(
        """
        UPDATE account_balances
        SET pending_balance = ?,
            settled_balance = ?,
            frozen_balance = ?,
            debt_balance = ?,
            withdrawn_total = ?,
            pending_withdrawal = ?,
            raw_settled_balance = ?
        WHERE entity_id = ? AND currency = ?
        """,
        (
            fmt_money(bals["PENDING"], decimals),
            fmt_money(bals["SETTLED"], decimals),
            fmt_money(bals["FROZEN"], decimals),
            fmt_money(bals["DEBT"], decimals),
            fmt_money(bals["WITHDRAWN"], decimals),
            fmt_money(bals["PENDING_WITHDRAWAL"], decimals),
            fmt_money(bals["RAW_SETTLED"], decimals),
            entity_id,
            currency,
        ),
    )


def append_movement(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    pool: str,
    delta: Decimal,
    decimals: int,
    *,
    order_id: str | None,
    ref_id: str | None,
    recorded_at: str,
) -> None:
    if delta == ZERO:
        return
    conn.execute(
        """
        INSERT INTO account_movements(entity_id, currency, pool, delta, order_id, ref_id, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (entity_id, currency, pool, fmt_money(delta, decimals), order_id, ref_id, recorded_at),
    )


def post_pending_delta(
    conn: sqlite3.Connection,
    entity_id: str | None,
    currency: str,
    delta: Decimal,
    decimals: int,
    *,
    order_id: str | None,
    ref_id: str | None,
    recorded_at: str,
) -> None:
    """将待结算担保款记入实体的 PENDING 资金池。"""
    if not entity_id or delta == ZERO:
        return
    bals = ensure_balance_row(conn, entity_id, currency)
    bals["PENDING"] = bals["PENDING"] + delta
    _save_balance_row(conn, entity_id, currency, bals, decimals)
    append_movement(
        conn, entity_id, currency, "PENDING", delta, decimals,
        order_id=order_id, ref_id=ref_id, recorded_at=recorded_at,
    )


def post_frozen_delta(
    conn: sqlite3.Connection,
    entity_id: str | None,
    currency: str,
    delta: Decimal,
    decimals: int,
    *,
    order_id: str | None,
    ref_id: str | None,
    recorded_at: str,
) -> None:
    """调整实体的风控冻结池（支持超额挂冻与结案解冻）。"""
    if not entity_id or delta == ZERO:
        return
    bals = ensure_balance_row(conn, entity_id, currency)
    bals["FROZEN"] = max(ZERO, bals["FROZEN"] + delta)
    _save_balance_row(conn, entity_id, currency, bals, decimals)
    append_movement(
        conn, entity_id, currency, "FROZEN", delta, decimals,
        order_id=order_id, ref_id=ref_id, recorded_at=recorded_at,
    )


def post_settled_delta(
    conn: sqlite3.Connection,
    entity_id: str | None,
    currency: str,
    delta: Decimal,
    decimals: int,
    *,
    order_id: str | None,
    ref_id: str | None,
    recorded_at: str,
) -> Decimal:
    """向已结算资金流记账：正数优先填平 debt_balance，扣款导致净结余跌破 0 自动记入 debt_balance。

    返回本次新增的穿仓欠款金额（若未新增欠款则为 0）。
    """
    if not entity_id or delta == ZERO:
        return ZERO
    bals = ensure_balance_row(conn, entity_id, currency)
    debt_before = bals["DEBT"]
    bals["RAW_SETTLED"] = bals["RAW_SETTLED"] + delta
    _save_balance_row(conn, entity_id, currency, bals, decimals)
    append_movement(
        conn, entity_id, currency, "SETTLED", delta, decimals,
        order_id=order_id, ref_id=ref_id, recorded_at=recorded_at,
    )
    return max(ZERO, bals["DEBT"] - debt_before)


def post_withdrawal_pool_delta(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    *,
    pending_wd_delta: Decimal = ZERO,
    withdrawn_delta: Decimal = ZERO,
    decimals: int,
    ref_id: str,
    recorded_at: str,
) -> None:
    """原子更新提现冻结池（PENDING_WITHDRAWAL）与已提现累计池（WITHDRAWN）。"""
    bals = ensure_balance_row(conn, entity_id, currency)
    bals["PENDING_WITHDRAWAL"] = max(ZERO, bals["PENDING_WITHDRAWAL"] + pending_wd_delta)
    bals["WITHDRAWN"] = max(ZERO, bals["WITHDRAWN"] + withdrawn_delta)
    _save_balance_row(conn, entity_id, currency, bals, decimals)
    if pending_wd_delta != ZERO:
        append_movement(
            conn, entity_id, currency, "PENDING_WITHDRAWAL", pending_wd_delta, decimals,
            order_id=None, ref_id=ref_id, recorded_at=recorded_at,
        )
    if withdrawn_delta != ZERO:
        append_movement(
            conn, entity_id, currency, "WITHDRAWN", withdrawn_delta, decimals,
            order_id=None, ref_id=ref_id, recorded_at=recorded_at,
        )


def offset_settled_against_debt(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    decimals: int,
    *,
    ref_id: str,
    recorded_at: str,
) -> Decimal:
    """统一状态机下正结余已自动与欠款互抵，此函数保持接口兼容并返回 0。"""
    return ZERO


def release_order_pending(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    release_id: str,
    currency: str,
    decimals: int,
    merchant_id: str | None,
    agent_id: str | None,
    rider_id: str | None,
    pending_merchant: Decimal,
    pending_agent: Decimal,
    pending_rider: Decimal,
    recorded_at: str,
) -> None:
    """将单笔订单在途担保池资金结转至已结算池。"""
    for eid, amt in (
        (merchant_id, pending_merchant),
        (agent_id, pending_agent),
        (rider_id, pending_rider),
    ):
        if eid and amt != ZERO:
            post_pending_delta(
                conn, eid, currency, -amt, decimals,
                order_id=order_id, ref_id=release_id, recorded_at=recorded_at,
            )
            post_settled_delta(
                conn, eid, currency, amt, decimals,
                order_id=order_id, ref_id=release_id, recorded_at=recorded_at,
            )


def release_settlements(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    release_id = (payload.get("release_id") or "").strip()
    country = (payload.get("country") or "").strip().upper()
    if not release_id or not country:
        return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}
    try:
        release_until = norm_ts(payload.get("release_until"))
        recorded_at = norm_ts(payload.get("recorded_at") or payload.get("release_until"))
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}
    assert release_until is not None and recorded_at is not None

    existing = conn.execute(
        "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?",
        (release_id,),
    ).fetchone()
    if existing is not None:
        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": int(existing["released_orders_count"]),
        }

    rows = conn.execute(
        """
        SELECT order_id, settlement_currency, currency_decimals,
               COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) AS eff_merchant_id,
               COALESCE(pending_owner_agent_id, agent_id_at_occurrence) AS eff_agent_id,
               rider_id,
               pending_merchant, pending_agent, pending_rider
        FROM orders
        WHERE country = ?
          AND funds_stage = 'PENDING'
          AND release_due_at IS NOT NULL
          AND release_due_at <= ?
        ORDER BY release_due_at ASC, order_id ASC
        """,
        (country, release_until),
    ).fetchall()

    count = 0
    for idx, r in enumerate(rows):
        if idx > 0:
            check_stage_fault("FAIL_MID_RELEASE")
        decimals = int(r["currency_decimals"])
        release_order_pending(
            conn,
            order_id=r["order_id"],
            release_id=release_id,
            currency=r["settlement_currency"],
            decimals=decimals,
            merchant_id=r["eff_merchant_id"],
            agent_id=r["eff_agent_id"],
            rider_id=r["rider_id"],
            pending_merchant=Decimal(r["pending_merchant"]),
            pending_agent=Decimal(r["pending_agent"]),
            pending_rider=Decimal(r["pending_rider"]),
            recorded_at=recorded_at,
        )
        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED', release_id = ?, released_at = ?
            WHERE order_id = ?
            """,
            (release_id, recorded_at, r["order_id"]),
        )
        count += 1

    check_stage_fault("FAIL_MID_RELEASE")
    conn.execute(
        """
        INSERT INTO settlement_releases(release_id, country, release_until, recorded_at, released_orders_count)
        VALUES (?, ?, ?, ?, ?)
        """,
        (release_id, country, release_until, recorded_at, count),
    )
    return 200, {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": count,
    }


def query_balance_pools(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    *,
    as_of: str | None = None,
) -> dict[str, Decimal]:
    """返回指定实体与币种的全部资金池余额（支持 as_of 历史还原与跨轮兼容）。"""
    if as_of is None:
        row = conn.execute(
            """
            SELECT pending_balance, settled_balance, frozen_balance, debt_balance,
                   withdrawn_total, pending_withdrawal, raw_settled_balance
            FROM account_balances
            WHERE entity_id = ? AND currency = ?
            """,
            (entity_id, currency),
        ).fetchone()
        if row is None:
            return {
                "PENDING": ZERO,
                "RAW_SETTLED": ZERO,
                "SETTLED": ZERO,
                "FROZEN": ZERO,
                "DEBT": ZERO,
                "WITHDRAWN": ZERO,
                "PENDING_WITHDRAWAL": ZERO,
                "AVAILABLE": ZERO,
            }
        raw_s = (
            Decimal(row["raw_settled_balance"])
            if row["raw_settled_balance"] is not None
            else (Decimal(row["settled_balance"]) - Decimal(row["debt_balance"]))
        )
        bals = {
            "PENDING": Decimal(row["pending_balance"]),
            "RAW_SETTLED": raw_s,
            "SETTLED": Decimal(row["settled_balance"]),
            "FROZEN": Decimal(row["frozen_balance"]),
            "DEBT": Decimal(row["debt_balance"]),
            "WITHDRAWN": Decimal(row["withdrawn_total"]),
            "PENDING_WITHDRAWAL": Decimal(row["pending_withdrawal"]),
        }
        _derive_pools(bals)
        bals["AVAILABLE"] = compute_available(bals)
        return bals

    rows = conn.execute(
        """
        SELECT pool, delta FROM account_movements
        WHERE entity_id = ? AND currency = ? AND recorded_at <= ?
        """,
        (entity_id, currency, as_of),
    ).fetchall()
    pending = ZERO
    settled_m = ZERO
    debt_m = ZERO
    frozen = ZERO
    withdrawn = ZERO
    pending_wd = ZERO
    for r in rows:
        p = r["pool"]
        d = Decimal(r["delta"])
        if p == "PENDING":
            pending += d
        elif p == "SETTLED":
            settled_m += d
        elif p == "DEBT":
            debt_m += d
        elif p == "FROZEN":
            frozen += d
        elif p == "WITHDRAWN":
            withdrawn += d
        elif p == "PENDING_WITHDRAWAL":
            pending_wd += d

    # 兼容 R1/R2（穿仓写入 DEBT 池）与 R3（所有已结算变动直写 SETTLED 池）
    raw_settled = settled_m - debt_m
    bals = {
        "PENDING": pending,
        "RAW_SETTLED": raw_settled,
        "SETTLED": ZERO,
        "FROZEN": max(ZERO, frozen),
        "DEBT": ZERO,
        "WITHDRAWN": max(ZERO, withdrawn),
        "PENDING_WITHDRAWAL": max(ZERO, pending_wd),
    }
    _derive_pools(bals)
    bals["AVAILABLE"] = compute_available(bals)
    return bals


def get_account_balance(
    conn: sqlite3.Connection,
    entity_id: str,
    query: dict[str, str],
    actor_id: str,
) -> tuple[int, dict[str, Any]]:
    as_of_raw = query.get("as_of")
    try:
        as_of = norm_ts(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        return 400, {"ok": False, "error": "INVALID_AS_OF", "detail": str(exc)}

    if not is_actor_allowed_for_entity(conn, actor_id, entity_id, as_of=as_of):
        return 403, {"ok": False, "error": "FORBIDDEN"}

    currency = (query.get("currency") or "").strip().upper()
    if not currency:
        row = conn.execute(
            "SELECT currency FROM account_balances WHERE entity_id = ? LIMIT 1",
            (entity_id,),
        ).fetchone()
        currency = row["currency"] if row is not None else "EUR"

    decimals = get_currency_decimals(conn, currency)
    pools = query_balance_pools(conn, entity_id, currency, as_of=as_of)

    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_money(pools["PENDING"], decimals),
        "settled_balance": fmt_money(pools["SETTLED"], decimals),
        "frozen_balance": fmt_money(pools["FROZEN"], decimals),
        "debt_balance": fmt_money(pools["DEBT"], decimals),
        "withdrawn_total": fmt_money(pools["WITHDRAWN"], decimals),
        "pending_withdrawal": fmt_money(pools["PENDING_WITHDRAWAL"], decimals),
        "available_balance": fmt_money(pools["AVAILABLE"], decimals),
    }
