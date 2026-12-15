# -*- coding: utf-8 -*-
"""多资金池账户记账核心（pending / settled / frozen / debt / withdrawn）。

所有账户变动均同时落 account_events 审计流水，并在同一 SQLite 事务内完成。
"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from money import ApiError, fmt_money, parse_decimal, period_of, quantize
from periods_util import resolve_posting_period


PLATFORM_ENTITY = "PLATFORM"
TAX_ENTITY = "TAX_AUTHORITY"

ROLE_ENTITY_FALLBACK = {
    "platform": PLATFORM_ENTITY,
    "tax": TAX_ENTITY,
}


def role_entity(order_row, role: str) -> str | None:
    if role == "merchant":
        return order_row["merchant_id"]
    if role == "agent":
        return order_row["agent_id"]
    if role == "rider":
        return order_row["rider_id"]
    return ROLE_ENTITY_FALLBACK.get(role)


def _account_values(row) -> dict[str, Decimal]:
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
        "pending_balance": parse_decimal(row["pending_balance"], "pending_balance", allow_negative=True),
        "settled_balance": parse_decimal(row["settled_balance"], "settled_balance", allow_negative=True),
        "frozen_balance": parse_decimal(row["frozen_balance"], "frozen_balance", allow_negative=True),
        "debt_balance": parse_decimal(row["debt_balance"], "debt_balance", allow_negative=True),
        "withdrawn_total": parse_decimal(row["withdrawn_total"], "withdrawn_total", allow_negative=True),
        "pending_withdrawal": parse_decimal(row["pending_withdrawal"], "pending_withdrawal", allow_negative=True),
    }


def get_account_row(conn, entity_id: str, currency: str):
    return conn.execute(
        "SELECT * FROM accounts WHERE entity_id=? AND currency=?", (entity_id, currency)
    ).fetchone()


def get_account_values(conn, entity_id: str, currency: str) -> dict[str, Decimal]:
    return _account_values(get_account_row(conn, entity_id, currency))


def available_of(vals: dict[str, Decimal]) -> Decimal:
    avail = vals["settled_balance"] - vals["frozen_balance"] - vals["pending_withdrawal"]
    return avail if avail > 0 else Decimal("0")


def adjust_account(
    conn,
    entity_id: str | None,
    currency: str,
    decimals: int,
    *,
    event_type: str,
    pending_delta: Decimal = Decimal("0"),
    settled_delta: Decimal = Decimal("0"),
    frozen_delta: Decimal = Decimal("0"),
    debt_delta: Decimal = Decimal("0"),
    withdrawn_delta: Decimal = Decimal("0"),
    pending_withdrawal_delta: Decimal = Decimal("0"),
    order_id: str | None = None,
    release_id: str | None = None,
    occurred_at: str | None = None,
    recorded_at: str | None = None,
    source_id: str | None = None,
) -> None:
    if not entity_id:
        return
    deltas = (pending_delta, settled_delta, frozen_delta, debt_delta,
              withdrawn_delta, pending_withdrawal_delta)
    if not any(deltas):
        return
    row = get_account_row(conn, entity_id, currency)
    cur = _account_values(row)
    pending = quantize(cur["pending_balance"] + pending_delta, decimals)
    settled = quantize(cur["settled_balance"] + settled_delta, decimals)
    frozen = quantize(cur["frozen_balance"] + frozen_delta, decimals)
    debt = quantize(cur["debt_balance"] + debt_delta, decimals)
    withdrawn = quantize(cur["withdrawn_total"] + withdrawn_delta, decimals)
    pending_wd = quantize(cur["pending_withdrawal"] + pending_withdrawal_delta, decimals)
    vals = (
        fmt_money(pending, decimals),
        fmt_money(settled, decimals),
        fmt_money(frozen, decimals),
        fmt_money(debt, decimals),
        fmt_money(withdrawn, decimals),
        fmt_money(pending_wd, decimals),
    )
    if row is None:
        conn.execute(
            "INSERT INTO accounts(entity_id,currency,pending_balance,settled_balance,"
            "frozen_balance,debt_balance,withdrawn_total,pending_withdrawal) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (entity_id, currency, *vals),
        )
    else:
        conn.execute(
            "UPDATE accounts SET pending_balance=?, settled_balance=?, frozen_balance=?, "
            "debt_balance=?, withdrawn_total=?, pending_withdrawal=? "
            "WHERE entity_id=? AND currency=?",
            (*vals, entity_id, currency),
        )
    conn.execute(
        "INSERT INTO account_events(entity_id,currency,event_type,pending_delta,"
        "settled_delta,frozen_delta,debt_delta,withdrawn_delta,"
        "pending_withdrawal_delta,order_id,release_id,occurred_at,recorded_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            entity_id, currency, event_type,
            fmt_money(pending_delta, decimals),
            fmt_money(settled_delta, decimals),
            fmt_money(frozen_delta, decimals),
            fmt_money(debt_delta, decimals),
            fmt_money(withdrawn_delta, decimals),
            fmt_money(pending_withdrawal_delta, decimals),
            order_id, release_id, occurred_at, recorded_at,
        ),
    )


def insert_ledger_entry(
    conn,
    *,
    order_id: str | None,
    entry_type: str,
    currency: str,
    decimals: int,
    merchant_id: str | None = None,
    agent_id: str | None = None,
    rider_id: str | None = None,
    store_id: str | None = None,
    merchant_delta: Decimal = Decimal("0"),
    platform_delta: Decimal = Decimal("0"),
    agent_delta: Decimal = Decimal("0"),
    rider_delta: Decimal = Decimal("0"),
    tax_delta: Decimal = Decimal("0"),
    customer_cash_delta: Decimal = Decimal("0"),
    occurred_at: str | None = None,
    recorded_at: str | None = None,
    explanation: str | None = None,
    source_type: str | None = None,
    source_id: str | None = None,
    period: str | None = None,
    country: str | None = None,
) -> None:
    natural_period = period if period is not None else period_of(occurred_at)
    final_period = resolve_posting_period(conn, country, natural_period, recorded_at)
    conn.execute(
        "INSERT INTO ledger_entries(order_id,store_id,country,source_type,source_id,entry_type,period,"
        "currency,merchant_id,agent_id,rider_id,merchant_delta,platform_delta,agent_delta,"
        "rider_delta,tax_delta,customer_cash_delta,occurred_at,recorded_at,explanation) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            order_id or "", store_id, country, source_type, source_id, entry_type,
            final_period,
            currency, merchant_id, agent_id, rider_id,
            fmt_money(merchant_delta, decimals),
            fmt_money(platform_delta, decimals),
            fmt_money(agent_delta, decimals),
            fmt_money(rider_delta, decimals),
            fmt_money(tax_delta, decimals),
            fmt_money(customer_cash_delta, decimals),
            occurred_at, recorded_at, explanation,
        ),
    )


def credit_settled(conn, entity_id, currency, decimals, amount: Decimal, *, event_type: str,
                   order_id=None, release_id=None, occurred_at=None, recorded_at=None) -> None:
    if amount == 0:
        return
    adjust_account(
        conn, entity_id, currency, decimals, event_type=event_type,
        settled_delta=amount, order_id=order_id, release_id=release_id,
        occurred_at=occurred_at, recorded_at=recorded_at,
    )


def debit_settled(conn, entity_id, currency, decimals, amount: Decimal, *, event_type: str,
                  order_id=None, release_id=None, occurred_at=None, recorded_at=None) -> Decimal:
    """从已结算可用余额扣款；不足部分自动记入 debt_balance，返回新增欠款。"""
    if not entity_id or amount <= 0:
        return Decimal("0")
    vals = get_account_values(conn, entity_id, currency)
    avail = available_of(vals)
    if amount <= avail:
        from_settled = amount
        excess = Decimal("0")
    else:
        from_settled = avail
        excess = quantize(amount - avail, decimals)
    adjust_account(
        conn, entity_id, currency, decimals, event_type=event_type,
        settled_delta=-from_settled, debt_delta=excess,
        order_id=order_id, release_id=release_id,
        occurred_at=occurred_at, recorded_at=recorded_at,
    )
    return excess


def apply_signed_settled(conn, entity_id, currency, decimals, delta: Decimal, *, event_type: str,
                         order_id=None, release_id=None, occurred_at=None, recorded_at=None) -> Decimal:
    """正数计入 settled，负数走 available->debt 扣款逻辑，返回新增欠款。"""
    if not entity_id or delta == 0:
        return Decimal("0")
    if delta > 0:
        credit_settled(conn, entity_id, currency, decimals, delta, event_type=event_type,
                       order_id=order_id, release_id=release_id,
                       occurred_at=occurred_at, recorded_at=recorded_at)
        return Decimal("0")
    return debit_settled(conn, entity_id, currency, decimals, -delta, event_type=event_type,
                         order_id=order_id, release_id=release_id,
                         occurred_at=occurred_at, recorded_at=recorded_at)


def auto_offset_debt(conn, entity_id, currency, decimals, *, event_type: str = "DEBT_OFFSET",
                     order_id=None, release_id=None, occurred_at=None, recorded_at=None) -> Decimal:
    if not entity_id:
        return Decimal("0")
    vals = get_account_values(conn, entity_id, currency)
    debt = vals["debt_balance"]
    if debt <= 0:
        return Decimal("0")
    avail = available_of(vals)
    if avail <= 0:
        return Decimal("0")
    recovered = quantize(min(avail, debt), decimals)
    if recovered <= 0:
        return Decimal("0")
    adjust_account(
        conn, entity_id, currency, decimals, event_type=event_type,
        settled_delta=-recovered, debt_delta=-recovered,
        order_id=order_id, release_id=release_id,
        occurred_at=occurred_at, recorded_at=recorded_at,
    )
    return recovered


# ----------------------------------------------------------------------
# 订单级待结算组件（支持部分退款与提前追偿）
# ----------------------------------------------------------------------
def ensure_order_pending(conn, order_row) -> dict[str, Decimal]:
    order_id = order_row["order_id"]
    rows = conn.execute(
        "SELECT * FROM order_pending WHERE order_id=?", (order_id,)
    ).fetchall()
    if rows:
        return {r["role"]: parse_decimal(r["amount"], "amount", allow_negative=True) for r in rows}
    splits = json.loads(order_row["splits_json"] or "{}")
    decimals = int(order_row["currency_decimals"])
    currency = order_row["settlement_currency"]
    mapping = (
        ("merchant", "merchant_net"),
        ("platform", "platform_net"),
        ("agent", "agent_net"),
        ("rider", "rider_net"),
        ("tax", "tax_amount"),
    )
    out: dict[str, Decimal] = {}
    for role, key in mapping:
        if key not in splits:
            continue
        amt = parse_decimal(splits.get(key, "0"), key, allow_negative=True)
        if amt == 0:
            continue
        entity_id = role_entity(order_row, role)
        conn.execute(
            "INSERT OR REPLACE INTO order_pending(order_id,role,entity_id,currency,decimals,amount) "
            "VALUES (?,?,?,?,?,?)",
            (order_id, role, entity_id, currency, decimals, fmt_money(amt, decimals)),
        )
        out[role] = amt
    return out


def apply_pending_deltas(conn, order_row, deltas: dict[str, Decimal], *, event_type: str,
                         occurred_at=None, recorded_at=None) -> None:
    order_id = order_row["order_id"]
    currency = order_row["settlement_currency"]
    decimals = int(order_row["currency_decimals"])
    ensure_order_pending(conn, order_row)
    for role, delta in deltas.items():
        if delta == 0:
            continue
        entity_id = role_entity(order_row, role)
        row = conn.execute(
            "SELECT * FROM order_pending WHERE order_id=? AND role=?", (order_id, role)
        ).fetchone()
        old = parse_decimal(row["amount"], "amount", allow_negative=True) if row else Decimal("0")
        new = quantize(old + delta, decimals)
        if row is None:
            conn.execute(
                "INSERT INTO order_pending(order_id,role,entity_id,currency,decimals,amount) "
                "VALUES (?,?,?,?,?,?)",
                (order_id, role, entity_id, currency, decimals, fmt_money(new, decimals)),
            )
        else:
            conn.execute(
                "UPDATE order_pending SET amount=? WHERE order_id=? AND role=?",
                (fmt_money(new, decimals), order_id, role),
            )
        adjust_account(
            conn, entity_id, currency, decimals, event_type=event_type,
            pending_delta=delta, order_id=order_id,
            occurred_at=occurred_at, recorded_at=recorded_at,
        )


def all_pending_zero(conn, order_id: str) -> bool:
    rows = conn.execute(
        "SELECT amount FROM order_pending WHERE order_id=?", (order_id,)
    ).fetchall()
    for r in rows:
        if parse_decimal(r["amount"], "amount", allow_negative=True) != 0:
            return False
    return True


def transfer_order_pending_to_settled(
    conn, order_row, *, roles: list[str] | None = None, event_type: str,
    release_id=None, occurred_at=None, recorded_at=None,
) -> Decimal:
    """结转订单待结算组件；负数组件走扣款/欠款逻辑。返回结转的正数合计。"""
    order_id = order_row["order_id"]
    currency = order_row["settlement_currency"]
    decimals = int(order_row["currency_decimals"])
    ensure_order_pending(conn, order_row)
    rows = conn.execute(
        "SELECT * FROM order_pending WHERE order_id=?", (order_id,)
    ).fetchall()
    total_positive = Decimal("0")
    for r in rows:
        role = r["role"]
        if roles is not None and role not in roles:
            continue
        amt = parse_decimal(r["amount"], "amount", allow_negative=True)
        if amt == 0:
            continue
        entity_id = r["entity_id"] or role_entity(order_row, role)
        conn.execute(
            "UPDATE order_pending SET amount=? WHERE order_id=? AND role=?",
            (fmt_money(Decimal("0"), decimals), order_id, role),
        )
        if amt > 0:
            total_positive += amt
            adjust_account(
                conn, entity_id, currency, decimals, event_type=event_type,
                pending_delta=-amt, settled_delta=amt,
                order_id=order_id, release_id=release_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )
        else:
            # 清除负pending（加回 pending），随后按扣款逻辑结转负数到 settled/debt
            adjust_account(
                conn, entity_id, currency, decimals, event_type=event_type + "_CLEAR",
                pending_delta=-amt,
                order_id=order_id, release_id=release_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )
            debit_settled(
                conn, entity_id, currency, decimals, -amt, event_type=event_type,
                order_id=order_id, release_id=release_id,
                occurred_at=occurred_at, recorded_at=recorded_at,
            )
    return total_positive
