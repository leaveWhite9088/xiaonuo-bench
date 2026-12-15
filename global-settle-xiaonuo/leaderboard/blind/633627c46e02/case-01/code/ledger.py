# -*- coding: utf-8 -*-
"""总账簿记与多资金池账户操作。

设计要点：
  - 每笔结算写一条五方分录（ledger_entries），商家净额为守恒残差项；
  - 商家/代理/骑手三方非零变动进入 order_funds（在途担保池），
    由 settlements/release 统一结转 PENDING -> RELEASED；
  - account_movements 记录资金池逐笔流水，支撑 as_of 任意时点余额回放。
"""
from __future__ import annotations

from decimal import Decimal

from money import ZERO, dec_str

POOL_FIELDS = {
    "pending": "pending",
    "settled": "settled",
    "frozen": "frozen",
    "debt": "debt",
    "withdrawn": "withdrawn",
    "pending_withdrawal": "pending_withdrawal",
}


def next_entry_id(conn) -> str:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM ledger_entries").fetchone()
    return f"LE_{int(row[0]) + 1:04d}"


def resolve_open_period(conn, country: str | None, natural_period: str | None,
                        recorded_at: str | None) -> str | None:
    """封账路由：自然归属月/系统记录月取大者起，找到该国第一个未关账会计月。"""
    if not natural_period:
        return natural_period
    anchor = natural_period
    if recorded_at and recorded_at[:7] > anchor:
        anchor = recorded_at[:7]
    if not country:
        return anchor
    period = anchor
    for _ in range(1200):  # 100 年护栏
        closed = conn.execute(
            "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?", (country, period)
        ).fetchone()
        if closed is None:
            return period
        year, month = int(period[:4]), int(period[5:7])
        month += 1
        if month > 12:
            year, month = year + 1, 1
        period = f"{year:04d}-{month:02d}"
    return period


def entry_country(conn, country: str | None, order_id: str | None) -> str | None:
    if country:
        return country
    if order_id:
        row = conn.execute(
            "SELECT country FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if row and row["country"]:
            return row["country"]
    return country


def append_entry(conn, *, order_id: str, entry_type: str, period: str | None, currency: str | None,
                 merchant_id, agent_id, rider_id, deltas: dict[str, Decimal],
                 customer_cash: Decimal, occurred_at, recorded_at, explanation: str,
                 country: str | None = None) -> str:
    """写总账分录：国家自动归集 + 已关账期间自动顺延至首个未关账月（严禁改写封账历史）。"""
    country = entry_country(conn, country, order_id if order_id and _is_order_id(conn, order_id) else None)
    period = resolve_open_period(conn, country, period, recorded_at)
    entry_id = next_entry_id(conn)
    conn.execute(
        """INSERT INTO ledger_entries
           (entry_id, order_id, entry_type, period, currency, merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
            customer_cash_delta, occurred_at, recorded_at, explanation, country)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (entry_id, order_id, entry_type, period, currency, merchant_id, agent_id, rider_id,
         dec_str(deltas.get("merchant", ZERO)), dec_str(deltas.get("platform", ZERO)),
         dec_str(deltas.get("agent", ZERO)), dec_str(deltas.get("rider", ZERO)),
         dec_str(deltas.get("tax", ZERO)), dec_str(customer_cash),
         occurred_at, recorded_at, explanation, country),
    )
    return entry_id


def _is_order_id(conn, order_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM orders WHERE order_id = ? LIMIT 1", (order_id,)
    ).fetchone() is not None


def bump_account(conn, entity_id: str, currency: str, pool: str, delta: Decimal,
                 *, order_id: str | None = None, ref_kind: str | None = None,
                 ref_id: str | None = None, recorded_at: str | None = None) -> None:
    """对（实体, 币种）账户的指定资金池做定点加减，并落一条流水。"""
    if delta == 0:
        return
    field = POOL_FIELDS[pool]
    row = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO accounts(entity_id, currency) VALUES (?, ?)", (entity_id, currency)
        )
        current = ZERO
    else:
        current = Decimal(row[field] or "0")
    conn.execute(
        f"UPDATE accounts SET {field} = ? WHERE entity_id = ? AND currency = ?",
        (dec_str(current + delta), entity_id, currency),
    )
    conn.execute(
        """INSERT INTO account_movements
           (entity_id, currency, pool, delta, order_id, ref_kind, ref_id, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (entity_id, currency, pool, dec_str(delta), order_id, ref_kind, ref_id, recorded_at),
    )


def stage_order_funds(conn, order_id: str, currency: str, entity_deltas: dict[str, Decimal],
                      recorded_at: str | None) -> None:
    """结算落 pending：订单级在途款登记 + 账户 pending 池增减。"""
    for entity_id, delta in entity_deltas.items():
        if delta == 0:
            continue
        conn.execute(
            """INSERT INTO order_funds(order_id, entity_id, currency, delta, state)
               VALUES (?, ?, ?, ?, 'PENDING')""",
            (order_id, entity_id, currency, dec_str(delta)),
        )
        bump_account(conn, entity_id, currency, "pending", delta,
                     order_id=order_id, ref_kind="SETTLE", ref_id=order_id, recorded_at=recorded_at)


def release_order_funds(conn, order_id: str, release_id: str, recorded_at: str | None) -> bool:
    """把该订单的在途款从 pending 结转 settled；返回是否存在在途款。

    结转进 settled 后自动优先冲抵该实体的穿仓欠款（debt_balance）。
    """
    rows = conn.execute(
        "SELECT * FROM order_funds WHERE order_id = ? AND state = 'PENDING'", (order_id,)
    ).fetchall()
    for row in rows:
        delta = Decimal(row["delta"])
        entity_id, currency = row["entity_id"], row["currency"]
        bump_account(conn, entity_id, currency, "pending", -delta,
                     order_id=order_id, ref_kind="RELEASE", ref_id=release_id, recorded_at=recorded_at)
        bump_account(conn, entity_id, currency, "settled", delta,
                     order_id=order_id, ref_kind="RELEASE", ref_id=release_id, recorded_at=recorded_at)
        conn.execute("UPDATE order_funds SET state = 'RELEASED' WHERE seq = ?", (row["seq"],))
        auto_offset_debt(conn, entity_id, currency, order_id=order_id, ref_id=release_id,
                         recorded_at=recorded_at)
    return bool(rows)


def _account_pools(conn, entity_id: str, currency: str) -> dict[str, Decimal]:
    row = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
    ).fetchone()
    if row is None:
        return {p: ZERO for p in POOL_FIELDS}
    return {p: Decimal(row[p] or "0") for p in POOL_FIELDS}


def auto_offset_debt(conn, entity_id: str, currency: str, *, order_id=None, ref_id=None,
                     recorded_at=None) -> Decimal:
    """settle 入账后自动冲抵欠款：可用资金优先偿还 debt，返回本次偿还额。"""
    pools = _account_pools(conn, entity_id, currency)
    available = pools["settled"] - pools["frozen"] - pools["pending_withdrawal"]
    pay = min(pools["debt"], max(available, ZERO))
    if pay <= 0:
        return ZERO
    bump_account(conn, entity_id, currency, "settled", -pay,
                 order_id=order_id, ref_kind="DEBT_OFFSET", ref_id=ref_id, recorded_at=recorded_at)
    bump_account(conn, entity_id, currency, "debt", -pay,
                 order_id=order_id, ref_kind="DEBT_OFFSET", ref_id=ref_id, recorded_at=recorded_at)
    return pay


def take_from_entity(conn, entity_id: str, currency: str, amount: Decimal, *,
                      order_id: str | None = None, ref_kind: str = "DEBIT",
                      ref_id: str | None = None, recorded_at: str | None = None) -> Decimal:
    """从实体账户扣款 `amount`（>0）：本单在途池优先 -> 可用结算款 -> 穿仓欠款。

    返回转入 debt_balance 的穿仓金额。available_balance 永不为负（不足部分进欠款池）。
    """
    remaining = amount
    if order_id:
        rows = conn.execute(
            """SELECT * FROM order_funds
               WHERE order_id = ? AND entity_id = ? AND state = 'PENDING' AND CAST(delta AS REAL) > 0""",
            (order_id, entity_id),
        ).fetchall()
        for row in rows:
            positive = Decimal(row["delta"])
            take = min(remaining, positive)
            if take <= 0:
                break
            conn.execute(
                "UPDATE order_funds SET delta = ? WHERE seq = ?",
                (dec_str(positive - take), row["seq"]),
            )
            bump_account(conn, entity_id, currency, "pending", -take,
                         order_id=order_id, ref_kind=ref_kind, ref_id=ref_id, recorded_at=recorded_at)
            remaining -= take

    if remaining > 0:
        pools = _account_pools(conn, entity_id, currency)
        available = pools["settled"] - pools["frozen"] - pools["pending_withdrawal"]
        take = min(remaining, max(available, ZERO))
        if take > 0:
            bump_account(conn, entity_id, currency, "settled", -take,
                         order_id=order_id, ref_kind=ref_kind, ref_id=ref_id, recorded_at=recorded_at)
            remaining -= take
    if remaining > 0:
        bump_account(conn, entity_id, currency, "debt", remaining,
                     order_id=order_id, ref_kind=ref_kind + "_DEBT", ref_id=ref_id, recorded_at=recorded_at)
        return remaining
    return ZERO


def credit_settled(conn, entity_id: str, currency: str, amount: Decimal, *,
                    order_id: str | None = None, ref_kind: str = "CREDIT",
                    ref_id: str | None = None, recorded_at: str | None = None) -> None:
    """直接入 settled 池（月度回补等多退少补正向项），并自动冲抵欠款。"""
    if amount == 0:
        return
    bump_account(conn, entity_id, currency, "settled", amount,
                 order_id=order_id, ref_kind=ref_kind, ref_id=ref_id, recorded_at=recorded_at)
    auto_offset_debt(conn, entity_id, currency, order_id=order_id, ref_id=ref_id, recorded_at=recorded_at)
