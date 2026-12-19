# -*- coding: utf-8 -*-
"""增值服务费扣收与穿仓欠款（debt_balance）主动追偿冲抵。"""
from __future__ import annotations

import sqlite3

import permissions
from ledger import POOL_DEBT, POOL_PENDING, POOL_SETTLED, adjust_pool, insert_ledger_entry, post_delta
from money import AmountError, fmt_minor, parse_decimal, to_minor
from timeutil import period_of, parse_iso
from pricing import assert_conserved


class _ChargeDelta:
    __slots__ = ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")

    def __init__(self, merchant, platform, tax):
        self.merchant_net = merchant
        self.platform_net = platform
        self.agent_net = 0
        self.rider_net = 0
        self.tax_amount = tax
        self.customer_paid = merchant + platform + tax


def value_added_charge(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    charge_id = payload.get("charge_id")
    merchant_id = payload.get("merchant_id")
    currency = payload.get("currency")
    if not charge_id or not merchant_id or not currency:
        return 400, {"ok": False, "error": "INVALID_CHARGE"}
    if permissions.fetch_node(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "MERCHANT_NOT_FOUND", "merchant_id": merchant_id}
    existing = conn.execute(
        "SELECT * FROM value_added_charges WHERE charge_id = ?", (charge_id,)
    ).fetchone()
    if existing is not None:
        decimals = int(existing["decimals"])
        return 200, {
            "ok": True,
            "charge_id": charge_id,
            "total_charged": fmt_minor(int(existing["total_minor"]), decimals),
            "debt_incurred": fmt_minor(int(existing["debt_minor"]), decimals),
        }
    decimals = 2
    from rules_engine import resolve_rule

    rule = resolve_rule(conn, payload.get("country") or "DE", payload.get("occurred_at"))
    if rule is not None:
        decimals = int(rule["currency_decimals"])
    try:
        ex = to_minor(parse_decimal(payload.get("amount_ex_tax", "0"), "amount_ex_tax"), decimals)
        rate = parse_decimal(payload.get("tax_rate", "0"), "tax_rate")
    except AmountError as exc:
        return 400, {"ok": False, "error": "INVALID_AMOUNT", "detail": str(exc)}
    if ex < 0 or rate < 0:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}
    tax = int((ex * rate).to_integral_value(rounding="ROUND_HALF_UP"))
    total = ex + tax

    occurred_at = payload.get("occurred_at") or payload.get("recorded_at")
    recorded_at = payload.get("recorded_at") or occurred_at
    delta = _ChargeDelta(-total, ex, tax)
    assert_conserved(delta)

    insert_ledger_entry(
        conn,
        order_id=charge_id,
        entry_type="VALUE_ADDED",
        period=(occurred_at or "")[:7],
        currency=currency,
        merchant_id=merchant_id,
        agent_id=None,
        rider_id=None,
        splits=delta,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        explanation=f"Value-added service charge ({payload.get('service_type')})",
    )
    debt = post_delta(conn, merchant_id, "MERCHANT", currency, decimals, -total,
                      order_id=charge_id, entry_type="VALUE_ADDED", occurred_at=occurred_at,
                      recorded_at=recorded_at, funds_stage="RELEASED")
    post_delta(conn, "PLATFORM", "PLATFORM", currency, decimals, ex, order_id=charge_id,
               entry_type="VALUE_ADDED", occurred_at=occurred_at, recorded_at=recorded_at,
               funds_stage="RELEASED")
    post_delta(conn, "TAX_AUTHORITY", "TAX", currency, decimals, tax, order_id=charge_id,
               entry_type="VALUE_ADDED", occurred_at=occurred_at, recorded_at=recorded_at,
               funds_stage="RELEASED")

    conn.execute(
        "INSERT INTO value_added_charges(charge_id, merchant_id, country, currency, decimals, service_type, "
        "amount_ex_minor, tax_minor, total_minor, debt_minor, period, occurred_at, recorded_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            charge_id, merchant_id, payload.get("country"), currency, decimals, payload.get("service_type"),
            ex, tax, total, debt, (occurred_at or "")[:7], occurred_at, recorded_at,
        ),
    )
    return 200, {"ok": True, "charge_id": charge_id, "total_charged": fmt_minor(total, decimals),
                 "debt_incurred": fmt_minor(debt, decimals)}


def debt_clawback(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    clawback_id = payload.get("clawback_id")
    merchant_id = payload.get("merchant_id")
    currency = payload.get("currency")
    if not clawback_id or not merchant_id or not currency:
        return 400, {"ok": False, "error": "INVALID_CLAWBACK"}
    recorded_at = payload.get("recorded_at") or payload.get("clawback_id") or "1970-01-01T00:00:00Z"
    row = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?", (merchant_id, currency)
    ).fetchone()
    if row is None:
        return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                     "recovered_amount": "0.00", "remaining_debt": "0.00"}
    decimals = int(row["decimals"])
    debt = int(row["debt_minor"])
    if debt <= 0:
        return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                     "recovered_amount": fmt_minor(0, decimals),
                     "remaining_debt": fmt_minor(0, decimals)}

    # 1) 把该商家已满担保期（due_at <= recorded_at）的待结算款提前结转
    items = conn.execute(
        "SELECT * FROM settlement_items WHERE released = 0 AND entity_id = ? AND currency = ? "
        "AND due_at <= ? ORDER BY seq ASC",
        (merchant_id, currency, recorded_at),
    ).fetchall()
    for item in items:
        amount = int(item["amount_minor"])
        adjust_pool(conn, merchant_id, currency, decimals, POOL_PENDING, -amount,
                    entity_type="MERCHANT", order_id=str(item["order_id"]), entry_type="CLAWBACK",
                    occurred_at=str(item["occurred_at"]), recorded_at=recorded_at)
        adjust_pool(conn, merchant_id, currency, decimals, POOL_SETTLED, amount,
                    entity_type="MERCHANT", order_id=str(item["order_id"]), entry_type="CLAWBACK",
                    occurred_at=str(item["occurred_at"]), recorded_at=recorded_at)
        conn.execute(
            "UPDATE settlement_items SET released = 1, release_id = ? WHERE seq = ?",
            (clawback_id, int(item["seq"])),
        )

    row = conn.execute(
        "SELECT settled_minor, debt_minor FROM accounts WHERE entity_id = ? AND currency = ?",
        (merchant_id, currency),
    ).fetchone()
    settled = max(0, int(row["settled_minor"]))
    debt = int(row["debt_minor"])
    recovered = min(settled, debt)
    if recovered > 0:
        adjust_pool(conn, merchant_id, currency, decimals, POOL_SETTLED, -recovered,
                    entity_type="MERCHANT", entry_type="DEBT_CLAWBACK", occurred_at=recorded_at,
                    recorded_at=recorded_at)
        adjust_pool(conn, merchant_id, currency, decimals, POOL_DEBT, -recovered,
                    entity_type="MERCHANT", entry_type="DEBT_CLAWBACK", occurred_at=recorded_at,
                    recorded_at=recorded_at)
        conn.execute(
            "INSERT INTO debt_ledger(entity_id, currency, delta_minor, reason, ref_id, recorded_at) "
            "VALUES(?,?,?,?,?,?)",
            (merchant_id, currency, -recovered, "CLAWBACK", clawback_id, recorded_at),
        )
    remaining = max(0, debt - recovered)
    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": fmt_minor(recovered, decimals),
        "remaining_debt": fmt_minor(remaining, decimals),
    }
