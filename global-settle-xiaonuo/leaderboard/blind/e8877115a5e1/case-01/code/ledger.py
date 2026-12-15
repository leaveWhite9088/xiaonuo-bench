# -*- coding: utf-8 -*-
"""总账与多资金池账本层。

三张表分工：
- ledger_entries   订单级五方分录（解释与审计用，五方之和恒等于顾客现金变动）
- accounts         实体 × 币种 的物化资金池（热路径 O(1) 查询）
- account_movements 每个资金池的流水（as_of 双时间线回溯与审计用）

pending 池的真相是 pending_allocations：某单某实体还有多少钱没释放，
账户 pending_balance 恒等于未释放分配额之和。

资金瀑布（所有负向分录共用）：
    本单在途款（仅订单级回冲）→ 其它在途款 → 已结算余额 → 穿仓欠款 debt_balance
正数分录进入在途池（订单仍在担保期）或已结算池（订单已释放）。
释放时若实体仍有欠款，释放款优先冲抵欠款，余款才进 settled_balance。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from money import ZERO, fmt, parse_amount

POOL_COLUMNS = {
    "PENDING": "pending_balance",
    "SETTLED": "settled_balance",
    "FROZEN": "frozen_balance",
    "DEBT": "debt_balance",
    "WITHDRAWN": "withdrawn_total",
    "PENDING_WITHDRAWAL": "pending_withdrawal",
}


def _dec(text: Any) -> Decimal:
    return parse_amount(text, "ledger", allow_negative=True)


def pool_value(conn, entity_id: str, currency: str, pool: str) -> Decimal:
    row = conn.execute(
        f"SELECT {POOL_COLUMNS[pool]} AS value FROM accounts WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()
    return _dec(row["value"]) if row is not None else ZERO


# ------------------------------------------------------------------ 分录
def next_entry_id(conn) -> str:
    row = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM ledger_entries").fetchone()
    return f"LE_{int(row['m']) + 1:04d}"


def _entity_country(conn, country: str | None, *entity_ids: str | None) -> str | None:
    if country:
        return country
    for entity_id in entity_ids:
        if not entity_id:
            continue
        row = conn.execute(
            "SELECT country FROM org_nodes WHERE node_id = ? AND country IS NOT NULL"
            " ORDER BY effective_from DESC, id DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is not None:
            return row["country"]
    return None


def post_entry(conn, *, order_id: str | None, entry_type: str, period: str, currency: str,
               merchant_id: str | None, agent_id: str | None, rider_id: str | None,
               merchant_delta: Decimal, platform_delta: Decimal, agent_delta: Decimal,
               rider_delta: Decimal, tax_delta: Decimal, customer_cash_delta: Decimal,
               occurred_at: str, recorded_at: str, explanation: str,
               ref_id: str | None = None, country: str | None = None) -> str:
    """写一条五方分录。期间统一过跨期寻址：已关账期间绝不允许再落账。"""
    from fiscal import resolve_period  # 延迟导入，避免循环依赖

    entry_id = next_entry_id(conn)
    resolved_country = _entity_country(conn, country, merchant_id, agent_id, rider_id)
    resolved_period = resolve_period(conn, resolved_country, period, recorded_at)
    conn.execute(
        """INSERT INTO ledger_entries
           (entry_id, order_id, entry_type, period, currency, merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, recorded_at, explanation, ref_id, country)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            entry_id, order_id, entry_type, resolved_period, currency, merchant_id, agent_id, rider_id,
            str(merchant_delta), str(platform_delta), str(agent_delta), str(rider_delta),
            str(tax_delta), str(customer_cash_delta), occurred_at, recorded_at, explanation,
            ref_id, resolved_country,
        ),
    )
    return entry_id


def entries_for_order(conn, order_id: str, as_of: str | None = None) -> list[Any]:
    sql = "SELECT * FROM ledger_entries WHERE order_id = ?"
    params: list[Any] = [order_id]
    if as_of:
        sql += " AND recorded_at <= ? AND occurred_at <= ?"
        params.extend([as_of, as_of])
    sql += " ORDER BY id ASC"
    return conn.execute(sql, params).fetchall()


def entry_to_dict(row, decimals: int) -> dict:
    return {
        "entry_id": row["entry_id"],
        "order_id": row["order_id"],
        "entry_type": row["entry_type"],
        "period": row["period"],
        "currency": row["currency"],
        "merchant_id": row["merchant_id"],
        "agent_id": row["agent_id"],
        "rider_id": row["rider_id"],
        "merchant_delta": fmt(_dec(row["merchant_delta"]), decimals),
        "platform_delta": fmt(_dec(row["platform_delta"]), decimals),
        "agent_delta": fmt(_dec(row["agent_delta"]), decimals),
        "rider_delta": fmt(_dec(row["rider_delta"]), decimals),
        "tax_delta": fmt(_dec(row["tax_delta"]), decimals),
        "customer_cash_delta": fmt(_dec(row["customer_cash_delta"]), decimals),
        "occurred_at": row["occurred_at"],
        "recorded_at": row["recorded_at"],
        "explanation": row["explanation"],
    }


# ------------------------------------------------------------------ 资金池
def _apply_account_delta(conn, entity_id: str, currency: str, pool: str,
                         delta: Decimal, recorded_at: str) -> None:
    column = POOL_COLUMNS[pool]
    row = conn.execute(
        f"SELECT {column} AS value FROM accounts WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO accounts (entity_id, currency, updated_at) VALUES (?, ?, ?)",
            (entity_id, currency, recorded_at),
        )
        current = ZERO
    else:
        current = _dec(row["value"])
    conn.execute(
        f"UPDATE accounts SET {column} = ?, updated_at = ? WHERE entity_id = ? AND currency = ?",
        (str(current + delta), recorded_at, entity_id, currency),
    )


def post_movement(conn, entity_id: str, currency: str, pool: str, delta: Decimal,
                  order_id: str | None, entry_id: str | None,
                  occurred_at: str, recorded_at: str) -> None:
    if delta == ZERO:
        return
    conn.execute(
        """INSERT INTO account_movements
           (entity_id, currency, pool, delta, order_id, entry_id, occurred_at, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (entity_id, currency, pool, str(delta), order_id, entry_id, occurred_at, recorded_at),
    )
    _apply_account_delta(conn, entity_id, currency, pool, delta, recorded_at)


def _allocate(conn, order_id: str, entity_id: str, currency: str, amount: Decimal,
              recorded_at: str) -> None:
    conn.execute(
        """INSERT INTO pending_allocations
           (order_id, entity_id, currency, amount, released, created_at)
           VALUES (?, ?, ?, ?, 0, ?)""",
        (order_id, entity_id, currency, str(amount), recorded_at),
    )


def _consume_allocations(conn, entity_id: str, currency: str, need: Decimal,
                         order_id: str | None, entry_id: str | None,
                         occurred_at: str, recorded_at: str) -> Decimal:
    """FIFO 冲抵未释放的 pending 分配；返回仍未冲抵完的金额。"""
    sql = ("SELECT id, amount FROM pending_allocations"
           " WHERE entity_id = ? AND currency = ? AND released = 0 AND amount != '0'")
    params: list[Any] = [entity_id, currency]
    if order_id is not None:
        sql += " AND order_id = ?"
        params.append(order_id)
    sql += " ORDER BY id ASC"
    for row in conn.execute(sql, params).fetchall():
        if need <= ZERO:
            break
        have = _dec(row["amount"])
        use = have if have <= need else need
        conn.execute(
            "UPDATE pending_allocations SET amount = ? WHERE id = ?",
            (str(have - use), row["id"]),
        )
        post_movement(conn, entity_id, currency, "PENDING", -use, order_id, entry_id,
                      occurred_at, recorded_at)
        need -= use
    return need


def apply_entity_delta(conn, entity_id: str | None, currency: str, delta: Decimal,
                       order_id: str, entry_id: str, occurred_at: str, recorded_at: str) -> Decimal:
    """结算入账：正数进 pending；负数 FIFO 冲抵在途款，余下记 debt。返回落入 debt 的金额。"""
    if not entity_id or delta == ZERO:
        return ZERO
    if delta > ZERO:
        _allocate(conn, order_id, entity_id, currency, delta, recorded_at)
        post_movement(conn, entity_id, currency, "PENDING", delta, order_id, entry_id,
                      occurred_at, recorded_at)
        return ZERO
    need = _consume_allocations(conn, entity_id, currency, -delta, None, entry_id,
                                occurred_at, recorded_at)
    if need > ZERO:
        post_movement(conn, entity_id, currency, "DEBT", need, order_id, entry_id,
                      occurred_at, recorded_at)
    return need


def apply_order_delta(conn, entity_id: str | None, currency: str, delta: Decimal,
                      order_id: str, entry_id: str | None, occurred_at: str, recorded_at: str,
                      order_pending: bool) -> Decimal:
    """订单级回冲（售后退款 / 追加骑手补贴）。

    订单仍在担保期 → 直接冲减本单在途款；订单已释放 → 冲减已结算余额，
    扣穿成负数的部分转穿仓欠款。返回落入 debt 的金额。
    """
    if not entity_id or delta == ZERO:
        return ZERO
    if delta > ZERO:
        if order_pending:
            _allocate(conn, order_id, entity_id, currency, delta, recorded_at)
            post_movement(conn, entity_id, currency, "PENDING", delta, order_id, entry_id,
                          occurred_at, recorded_at)
        else:
            post_movement(conn, entity_id, currency, "SETTLED", delta, order_id, entry_id,
                          occurred_at, recorded_at)
        return ZERO

    need = -delta
    if order_pending:
        need = _consume_allocations(conn, entity_id, currency, need, order_id, entry_id,
                                    occurred_at, recorded_at)
    if need > ZERO:
        settled = pool_value(conn, entity_id, currency, "SETTLED")
        use = settled if settled < need else need
        if use > ZERO:
            post_movement(conn, entity_id, currency, "SETTLED", -use, order_id, entry_id,
                          occurred_at, recorded_at)
            need -= use
    if need > ZERO:
        post_movement(conn, entity_id, currency, "DEBT", need, order_id, entry_id,
                      occurred_at, recorded_at)
    return need


def apply_charge_delta(conn, entity_id: str | None, currency: str, delta: Decimal,
                       entry_id: str | None, occurred_at: str, recorded_at: str) -> Decimal:
    """非订单级扣费（增值服务费 / 争议罚没 / 阶梯回补）：负数按 在途 → 已结算 → 欠款 瀑布冲抵。"""
    if not entity_id or delta == ZERO:
        return ZERO
    if delta > ZERO:
        post_movement(conn, entity_id, currency, "SETTLED", delta, None, entry_id,
                      occurred_at, recorded_at)
        return ZERO
    need = _consume_allocations(conn, entity_id, currency, -delta, None, entry_id,
                                occurred_at, recorded_at)
    if need > ZERO:
        settled = pool_value(conn, entity_id, currency, "SETTLED")
        use = settled if settled < need else need
        if use > ZERO:
            post_movement(conn, entity_id, currency, "SETTLED", -use, None, entry_id,
                          occurred_at, recorded_at)
            need -= use
    if need > ZERO:
        post_movement(conn, entity_id, currency, "DEBT", need, None, entry_id,
                      occurred_at, recorded_at)
    return need


def release_order(conn, order_id: str, occurred_at: str, recorded_at: str) -> bool:
    """把某单仍挂在 pending 的资金结转：先冲抵该实体欠款，余款进 settled。"""
    rows = conn.execute(
        """SELECT id, entity_id, currency, amount FROM pending_allocations
           WHERE order_id = ? AND released = 0 AND amount != '0' ORDER BY id ASC""",
        (order_id,),
    ).fetchall()
    moved = False
    for row in rows:
        amount = _dec(row["amount"])
        if amount <= ZERO:
            continue
        entity_id = row["entity_id"]
        currency = row["currency"]
        post_movement(conn, entity_id, currency, "PENDING", -amount, order_id, None,
                      occurred_at, recorded_at)
        debt = pool_value(conn, entity_id, currency, "DEBT")
        if debt > ZERO:
            use = debt if debt < amount else amount
            post_movement(conn, entity_id, currency, "DEBT", -use, order_id, None,
                          occurred_at, recorded_at)
            amount -= use
        if amount > ZERO:
            post_movement(conn, entity_id, currency, "SETTLED", amount, order_id, None,
                          occurred_at, recorded_at)
        conn.execute(
            "UPDATE pending_allocations SET released = 1, released_at = ? WHERE id = ?",
            (recorded_at, row["id"]),
        )
        moved = True
    conn.execute(
        "UPDATE orders SET funds_stage = 'RELEASED' WHERE order_id = ? AND funds_stage = 'PENDING'",
        (order_id,),
    )
    return moved


def pending_orders_due(conn, country: str, release_until: str) -> list[Any]:
    return conn.execute(
        """SELECT order_id FROM orders
           WHERE country = ? AND funds_stage = 'PENDING' AND due_date IS NOT NULL AND due_date <= ?
           ORDER BY due_date ASC, order_id ASC""",
        (country, release_until),
    ).fetchall()


def account_balance(conn, entity_id: str, currency: str, decimals: int,
                    as_of: str | None = None) -> dict:
    if as_of:
        rows = conn.execute(
            """SELECT pool, delta FROM account_movements
               WHERE entity_id = ? AND currency = ? AND recorded_at <= ? AND occurred_at <= ?""",
            (entity_id, currency, as_of, as_of),
        ).fetchall()
        sums: dict[str, Decimal] = {}
        for row in rows:
            sums[row["pool"]] = sums.get(row["pool"], ZERO) + _dec(row["delta"])
        values = {pool: sums.get(pool, ZERO) for pool in POOL_COLUMNS}
    else:
        row = conn.execute(
            "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (entity_id, currency)
        ).fetchone()
        values = {
            pool: (_dec(row[column]) if row is not None else ZERO)
            for pool, column in POOL_COLUMNS.items()
        }

    available = (values["SETTLED"] - values["FROZEN"]
                 - values["PENDING_WITHDRAWAL"] - values["DEBT"])
    if available < ZERO:
        available = ZERO  # 可用余额不可为负：冻结可超额挂账，欠款优先锁死
    return {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt(values["PENDING"], decimals),
        "settled_balance": fmt(values["SETTLED"], decimals),
        "frozen_balance": fmt(values["FROZEN"], decimals),
        "debt_balance": fmt(values["DEBT"], decimals),
        "withdrawn_total": fmt(values["WITHDRAWN"], decimals),
        "pending_withdrawal": fmt(values["PENDING_WITHDRAWAL"], decimals),
        "available_balance": fmt(available, decimals),
    }


# ------------------------------------------------------------------ 阶梯 GMV
def merchant_gmv(conn, merchant_id: str | None, period: str, currency: str) -> Decimal:
    if not merchant_id:
        return ZERO
    row = conn.execute(
        "SELECT gmv FROM merchant_gmv WHERE merchant_id = ? AND period = ? AND currency = ?",
        (merchant_id, period, currency),
    ).fetchone()
    return _dec(row["gmv"]) if row is not None else ZERO


def add_merchant_gmv(conn, merchant_id: str | None, period: str, currency: str,
                     delta: Decimal, recorded_at: str) -> None:
    """阶梯档位用的『当月有效不含税成交额』累加器（O(1) 命中，避免全表扫描）。

    退款会回冲该累加器，使后续订单的实时档位与真实有效成交额保持一致。
    """
    if not merchant_id or delta == ZERO:
        return
    current = merchant_gmv(conn, merchant_id, period, currency)
    conn.execute(
        """INSERT INTO merchant_gmv (merchant_id, period, currency, gmv, updated_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(merchant_id, period, currency)
           DO UPDATE SET gmv = excluded.gmv, updated_at = excluded.updated_at""",
        (merchant_id, period, currency, str(current + delta), recorded_at),
    )
