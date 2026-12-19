# -*- coding: utf-8 -*-
"""不可变总账分录、资金池流水事件、欠款自动冲抵与 T+N 释放服务。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from db import DatabaseManager, check_stage_fault, get_actor_id
from money import ValidationError, ZERO, fmt_dec, fmt_money, json_dumps, parse_iso, to_dec
from org_service import can_access_entity, resolve_org_node, resolve_rider
from rule_service import resolve_currency_decimals
from schema import next_sequence

PLATFORM_ENTITY_ID = "PLATFORM"
TAX_ENTITY_ID = "TAX"


def _d(raw: Any) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "ledger_amount")


def apply_balance_delta(
    conn,
    entity_id: str | None,
    currency: str,
    *,
    pending_delta: Decimal = ZERO,
    settled_delta: Decimal = ZERO,
    frozen_delta: Decimal = ZERO,
    debt_delta: Decimal = ZERO,
    withdrawn_delta: Decimal = ZERO,
    pending_withdrawal_delta: Decimal = ZERO,
    event_type: str = "BALANCE_DELTA",
    ref_id: str = "",
    recorded_at_us: int | None = None,
) -> None:
    if not entity_id:
        return
    if all(
        x == ZERO
        for x in (pending_delta, settled_delta, frozen_delta, debt_delta, withdrawn_delta, pending_withdrawal_delta)
    ):
        return

    row = conn.execute(
        """
        SELECT pending_balance, settled_balance, frozen_balance,
               debt_balance, withdrawn_total, pending_withdrawal
        FROM account_balances
        WHERE entity_id=? AND currency=?
        """,
        (entity_id, currency),
    ).fetchone()
    if row is None:
        conn.execute(
            """
            INSERT INTO account_balances(
                entity_id, currency, pending_balance, settled_balance,
                frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_id,
                currency,
                fmt_dec(pending_delta),
                fmt_dec(settled_delta),
                fmt_dec(frozen_delta),
                fmt_dec(debt_delta),
                fmt_dec(withdrawn_delta),
                fmt_dec(pending_withdrawal_delta),
            ),
        )
    else:
        conn.execute(
            """
            UPDATE account_balances
            SET pending_balance=?, settled_balance=?, frozen_balance=?,
                debt_balance=?, withdrawn_total=?, pending_withdrawal=?
            WHERE entity_id=? AND currency=?
            """,
            (
                fmt_dec(_d(row["pending_balance"]) + pending_delta),
                fmt_dec(_d(row["settled_balance"]) + settled_delta),
                fmt_dec(_d(row["frozen_balance"]) + frozen_delta),
                fmt_dec(_d(row["debt_balance"]) + debt_delta),
                fmt_dec(_d(row["withdrawn_total"]) + withdrawn_delta),
                fmt_dec(_d(row["pending_withdrawal"]) + pending_withdrawal_delta),
                entity_id,
                currency,
            ),
        )

    if recorded_at_us is not None:
        conn.execute(
            """
            INSERT INTO account_pool_events(
                entity_id, currency, event_type, ref_id,
                pending_delta, settled_delta, frozen_delta, debt_delta,
                withdrawn_delta, pending_withdrawal_delta, recorded_at_us
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_id,
                currency,
                event_type,
                ref_id,
                fmt_dec(pending_delta),
                fmt_dec(settled_delta),
                fmt_dec(frozen_delta),
                fmt_dec(debt_delta),
                fmt_dec(withdrawn_delta),
                fmt_dec(pending_withdrawal_delta),
                recorded_at_us,
            ),
        )


def normalize_entity_debt(
    conn,
    entity_id: str | None,
    currency: str,
    *,
    ref_id: str,
    recorded_at_us: int,
) -> tuple[Decimal, Decimal, Decimal]:
    """维持穿仓欠款不变量：free_settled = settled - withdrawn - pending_withdrawal >= 0，且与 debt_balance 互斥。

    返回 (debt_incurred, debt_offset, remaining_debt)。
    """
    if not entity_id or entity_id in (PLATFORM_ENTITY_ID, TAX_ENTITY_ID):
        return ZERO, ZERO, ZERO
    row = conn.execute(
        """
        SELECT settled_balance, debt_balance, withdrawn_total, pending_withdrawal
        FROM account_balances
        WHERE entity_id=? AND currency=?
        """,
        (entity_id, currency),
    ).fetchone()
    if row is None:
        return ZERO, ZERO, ZERO

    settled = _d(row["settled_balance"])
    debt = _d(row["debt_balance"])
    withdrawn = _d(row["withdrawn_total"])
    pending_wd = _d(row["pending_withdrawal"])
    free_settled = settled - withdrawn - pending_wd

    if free_settled < ZERO:
        deficit = -free_settled
        apply_balance_delta(
            conn,
            entity_id,
            currency,
            settled_delta=deficit,
            debt_delta=deficit,
            event_type="DEBT_INCURRED",
            ref_id=ref_id,
            recorded_at_us=recorded_at_us,
        )
        return deficit, ZERO, debt + deficit

    if free_settled > ZERO and debt > ZERO:
        offset = min(free_settled, debt)
        apply_balance_delta(
            conn,
            entity_id,
            currency,
            settled_delta=-offset,
            debt_delta=-offset,
            event_type="DEBT_OFFSET",
            ref_id=ref_id,
            recorded_at_us=recorded_at_us,
        )
        return ZERO, offset, debt - offset

    return ZERO, ZERO, debt


def _next_period(period: str) -> str:
    year = int(period[:4])
    month = int(period[5:7])
    month += 1
    if month > 12:
        year += 1
        month = 1
    return f"{year:04d}-{month:02d}"


def resolve_open_period(conn, country: str | None, natural_period: str, recorded_period: str | None = None) -> str:
    """从 max(自然归属月, 记录月) 起顺延寻址第一个未关账会计月，绝不写入已封账期间。"""
    cur = natural_period if not recorded_period else max(natural_period, recorded_period)
    if not country:
        return cur
    rows = conn.execute(
        "SELECT period FROM closed_periods WHERE country=?",
        (country.upper(),),
    ).fetchall()
    closed = {str(r["period"]) for r in rows}
    while cur in closed:
        cur = _next_period(cur)
    return cur


def record_ledger_entry(
    conn,
    *,
    order_id: str,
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
    funds_stage: str,
    occurred_at: str,
    occurred_at_us: int,
    recorded_at: str,
    recorded_at_us: int,
    explanation: str,
    source_event_id: str | None = None,
    goods_net_delta: Decimal = ZERO,
    commission_base_delta: Decimal = ZERO,
    platform_comm_delta: Decimal = ZERO,
    agent_comm_delta: Decimal = ZERO,
    rebate_paid_delta: Decimal = ZERO,
    tax_breakdown: dict[str, Decimal] | None = None,
    store_id: str | None = None,
    country: str | None = None,
    target_year: int | None = None,
    source_period: str | None = None,
    apply_to_balances: bool = True,
) -> tuple[str, Decimal, Decimal]:
    """写入不可变总账分录（自动避开已关账期间）并同步资金池变动。"""
    natural_period = source_period if source_period is not None else period
    if not country:
        orow = conn.execute("SELECT country FROM orders WHERE order_id=? LIMIT 1", (order_id,)).fetchone()
        if orow is not None and orow["country"]:
            country = str(orow["country"])
    if country:
        period = resolve_open_period(conn, country, period, recorded_at[:7])
    if target_year is None:
        target_year = int(occurred_at[:4]) if occurred_at else int(period[:4])

    seq = next_sequence(conn, "ledger_entry")
    entry_id = f"LE_{seq:04d}"
    tb_fmt = (
        {k: fmt_money(v, decimals) for k, v in tax_breakdown.items()}
        if tax_breakdown is not None
        else {}
    )
    conn.execute(
        """
        INSERT INTO ledger_entries(
            entry_id, order_id, entry_type, period, currency, currency_decimals,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
            customer_cash_delta, funds_stage,
            occurred_at, occurred_at_us, recorded_at, recorded_at_us,
            explanation, source_event_id,
            goods_net_delta, platform_comm_delta, agent_comm_delta,
            commission_base_delta, rebate_paid_delta, tax_breakdown_json,
            store_id, country, target_year, source_period
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            entry_id,
            order_id,
            entry_type,
            period,
            currency,
            decimals,
            merchant_id,
            agent_id,
            rider_id,
            fmt_dec(merchant_delta),
            fmt_dec(platform_delta),
            fmt_dec(agent_delta),
            fmt_dec(rider_delta),
            fmt_dec(tax_delta),
            fmt_dec(customer_cash_delta),
            funds_stage,
            occurred_at,
            occurred_at_us,
            recorded_at,
            recorded_at_us,
            explanation,
            source_event_id,
            fmt_dec(goods_net_delta),
            fmt_dec(platform_comm_delta),
            fmt_dec(agent_comm_delta),
            fmt_dec(commission_base_delta),
            fmt_dec(rebate_paid_delta),
            json_dumps(tb_fmt),
            store_id,
            country.upper() if country else None,
            int(target_year),
            natural_period,
        ),
    )

    debt_inc = ZERO
    debt_off = ZERO
    if apply_to_balances:
        if funds_stage == "PENDING":
            for eid, val in (
                (merchant_id, merchant_delta),
                (agent_id, agent_delta),
                (rider_id, rider_delta),
                (PLATFORM_ENTITY_ID, platform_delta),
                (TAX_ENTITY_ID, tax_delta),
            ):
                apply_balance_delta(
                    conn,
                    eid,
                    currency,
                    pending_delta=val,
                    event_type=entry_type,
                    ref_id=entry_id,
                    recorded_at_us=recorded_at_us,
                )
        elif funds_stage == "RELEASED":
            for eid, val in (
                (merchant_id, merchant_delta),
                (agent_id, agent_delta),
                (rider_id, rider_delta),
                (PLATFORM_ENTITY_ID, platform_delta),
                (TAX_ENTITY_ID, tax_delta),
            ):
                apply_balance_delta(
                    conn,
                    eid,
                    currency,
                    settled_delta=val,
                    event_type=entry_type,
                    ref_id=entry_id,
                    recorded_at_us=recorded_at_us,
                )
            debt_inc, debt_off, _ = normalize_entity_debt(
                conn, merchant_id, currency, ref_id=entry_id, recorded_at_us=recorded_at_us
            )
            normalize_entity_debt(
                conn, agent_id, currency, ref_id=entry_id, recorded_at_us=recorded_at_us
            )
            normalize_entity_debt(
                conn, rider_id, currency, ref_id=entry_id, recorded_at_us=recorded_at_us
            )

    return entry_id, debt_inc, debt_off


def format_ledger_entry_row(row) -> dict[str, Any]:
    dec = int(row["currency_decimals"])
    return {
        "entry_id": str(row["entry_id"]),
        "order_id": str(row["order_id"]),
        "entry_type": str(row["entry_type"]),
        "period": str(row["period"]),
        "currency": str(row["currency"]),
        "merchant_id": row["merchant_id"],
        "agent_id": row["agent_id"],
        "rider_id": row["rider_id"],
        "merchant_delta": fmt_money(_d(row["merchant_delta"]), dec),
        "platform_delta": fmt_money(_d(row["platform_delta"]), dec),
        "agent_delta": fmt_money(_d(row["agent_delta"]), dec),
        "rider_delta": fmt_money(_d(row["rider_delta"]), dec),
        "tax_delta": fmt_money(_d(row["tax_delta"]), dec),
        "customer_cash_delta": fmt_money(_d(row["customer_cash_delta"]), dec),
        "occurred_at": str(row["occurred_at"]),
        "recorded_at": str(row["recorded_at"]),
        "explanation": str(row["explanation"]),
    }


def release_due_orders_for_scope(
    conn,
    *,
    release_id: str,
    until_iso: str,
    until_us: int,
    rec_iso: str,
    rec_us: int,
    country: str | None = None,
    merchant_id: str | None = None,
    currency: str | None = None,
    enable_fault_hook: bool = True,
) -> int:
    """释放指定范围内已满担保期的 PENDING 订单（按实时净挂账额结转并自动冲抵欠款）。"""
    clauses = [
        "status IN ('COMPLETED', 'CANCELLED')",
        "funds_stage = 'PENDING'",
        "release_due_at_us IS NOT NULL",
        "release_due_at_us <= ?",
    ]
    params: list[Any] = [until_us]
    if country:
        clauses.append("country = ?")
        params.append(country.upper())
    if merchant_id:
        clauses.append("COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) = ?")
        params.append(merchant_id)
    if currency:
        clauses.append("settlement_currency = ?")
        params.append(currency.upper())

    due_orders = conn.execute(
        f"""
        SELECT order_id, settlement_currency,
               COALESCE(pending_owner_merchant_id, merchant_id_at_occurrence) AS eff_merchant_id,
               COALESCE(pending_owner_agent_id, agent_id_at_occurrence) AS eff_agent_id,
               rider_id
        FROM orders
        WHERE {' AND '.join(clauses)}
        ORDER BY order_id
        """,
        tuple(params),
    ).fetchall()

    released_count = 0
    for ord_row in due_orders:
        oid = str(ord_row["order_id"])
        ccy = str(ord_row["settlement_currency"])
        mid = ord_row["eff_merchant_id"]
        aid = ord_row["eff_agent_id"]
        rid = ord_row["rider_id"]

        # 聚合该订单在 PENDING 池的全部净流水（覆盖后续部分退款及骑手补贴调整）
        prows = conn.execute(
            """
            SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta
            FROM ledger_entries
            WHERE order_id=? AND funds_stage='PENDING'
            """,
            (oid,),
        ).fetchall()
        m_amt = sum((_d(r["merchant_delta"]) for r in prows), ZERO)
        p_amt = sum((_d(r["platform_delta"]) for r in prows), ZERO)
        a_amt = sum((_d(r["agent_delta"]) for r in prows), ZERO)
        r_amt = sum((_d(r["rider_delta"]) for r in prows), ZERO)
        t_amt = sum((_d(r["tax_delta"]) for r in prows), ZERO)

        conn.execute(
            """
            INSERT INTO settlement_release_events(
                release_id, order_id, currency, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
                released_at, released_at_us, recorded_at, recorded_at_us
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                release_id,
                oid,
                ccy,
                mid,
                aid,
                rid,
                fmt_dec(m_amt),
                fmt_dec(p_amt),
                fmt_dec(a_amt),
                fmt_dec(r_amt),
                fmt_dec(t_amt),
                until_iso,
                until_us,
                rec_iso,
                rec_us,
            ),
        )
        conn.execute(
            """
            UPDATE orders
            SET funds_stage='RELEASED',
                released_at=?, released_at_us=?,
                release_recorded_at=?, release_recorded_at_us=?,
                release_id=?
            WHERE order_id=?
            """,
            (until_iso, until_us, rec_iso, rec_us, release_id, oid),
        )
        ref = f"{release_id}:{oid}"
        for eid, val in (
            (mid, m_amt),
            (aid, a_amt),
            (rid, r_amt),
            (PLATFORM_ENTITY_ID, p_amt),
            (TAX_ENTITY_ID, t_amt),
        ):
            apply_balance_delta(
                conn,
                eid,
                ccy,
                pending_delta=-val,
                settled_delta=val,
                event_type="RELEASE",
                ref_id=ref,
                recorded_at_us=rec_us,
            )
        normalize_entity_debt(conn, mid, ccy, ref_id=ref, recorded_at_us=rec_us)
        normalize_entity_debt(conn, aid, ccy, ref_id=ref, recorded_at_us=rec_us)
        normalize_entity_debt(conn, rid, ccy, ref_id=ref, recorded_at_us=rec_us)

        released_count += 1
        if enable_fault_hook and released_count == 1:
            check_stage_fault("FAIL_MID_RELEASE")

    return released_count


def query_entity_pools(conn, entity_id: str, currency: str, as_of_us: int | None) -> dict[str, Decimal]:
    if as_of_us is None:
        row = conn.execute(
            """
            SELECT pending_balance, settled_balance, frozen_balance,
                   debt_balance, withdrawn_total, pending_withdrawal
            FROM account_balances
            WHERE entity_id=? AND currency=?
            """,
            (entity_id, currency),
        ).fetchone()
        if row is None:
            return {
                "pending_balance": ZERO,
                "settled_balance": ZERO,
                "frozen_balance": ZERO,
                "debt_balance": ZERO,
                "withdrawn_total": ZERO,
                "pending_withdrawal": ZERO,
            }
        return {k: _d(row[k]) for k in row.keys()}

    rows = conn.execute(
        """
        SELECT pending_delta, settled_delta, frozen_delta,
               debt_delta, withdrawn_delta, pending_withdrawal_delta
        FROM account_pool_events
        WHERE entity_id=? AND currency=? AND recorded_at_us <= ?
        """,
        (entity_id, currency, as_of_us),
    ).fetchall()
    return {
        "pending_balance": sum((_d(r["pending_delta"]) for r in rows), ZERO),
        "settled_balance": sum((_d(r["settled_delta"]) for r in rows), ZERO),
        "frozen_balance": sum((_d(r["frozen_delta"]) for r in rows), ZERO),
        "debt_balance": sum((_d(r["debt_delta"]) for r in rows), ZERO),
        "withdrawn_total": sum((_d(r["withdrawn_delta"]) for r in rows), ZERO),
        "pending_withdrawal": sum((_d(r["pending_withdrawal_delta"]) for r in rows), ZERO),
    }


class LedgerService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def release_settlements(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            release_id = str(payload.get("release_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            if not release_id or not country:
                raise ValidationError("release_id, country 不能为空")
            until_iso, until_us = parse_iso(payload.get("release_until"), "release_until")
            if payload.get("recorded_at") is None:
                rec_iso, rec_us = until_iso, until_us
            else:
                rec_iso, rec_us = parse_iso(payload.get("recorded_at"), "recorded_at")
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT release_id FROM release_batches WHERE release_id=?",
                (release_id,),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "release_id": release_id,
                    "duplicate": True,
                    "released_orders_count": 0,
                }

            released_count = release_due_orders_for_scope(
                conn,
                release_id=release_id,
                until_iso=until_iso,
                until_us=until_us,
                rec_iso=rec_iso,
                rec_us=rec_us,
                country=country,
                enable_fault_hook=True,
            )

            conn.execute(
                """
                INSERT INTO release_batches(
                    release_id, country, release_until, release_until_us,
                    recorded_at, recorded_at_us, released_orders_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (release_id, country, until_iso, until_us, rec_iso, rec_us, released_count),
            )

        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": released_count,
        }

    def _infer_currency(self, conn, entity_id: str) -> str:
        row = conn.execute(
            "SELECT currency FROM account_balances WHERE entity_id=? LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row is not None:
            return str(row["currency"])
        node = resolve_org_node(conn, entity_id)
        if node is not None:
            rrow = conn.execute(
                "SELECT settlement_currency FROM rules WHERE country=? ORDER BY seq DESC LIMIT 1",
                (node["country"],),
            ).fetchone()
            if rrow is not None:
                return str(rrow["settlement_currency"])
        rider = resolve_rider(conn, entity_id)
        if rider.get("country"):
            rrow = conn.execute(
                "SELECT settlement_currency FROM rules WHERE country=? ORDER BY seq DESC LIMIT 1",
                (rider["country"],),
            ).fetchone()
            if rrow is not None:
                return str(rrow["settlement_currency"])
        return "EUR"

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        try:
            as_of_iso, as_of_us = parse_iso(query.get("as_of"), "as_of", allow_none=True)
        except ValidationError as exc:
            return 400, {"ok": False, "error": "INVALID_ARGUMENT", "detail": str(exc)}

        actor_id = get_actor_id()
        conn = self.db.connect()
        try:
            if not can_access_entity(conn, actor_id, entity_id, as_of_us=as_of_us):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            raw_ccy = query.get("currency")
            currency = raw_ccy.strip().upper() if raw_ccy and raw_ccy.strip() else self._infer_currency(conn, entity_id)
            decimals = resolve_currency_decimals(conn, currency)

            pools = query_entity_pools(conn, entity_id, currency, as_of_us)
            raw_avail = (
                pools["settled_balance"]
                - pools["frozen_balance"]
                - pools["withdrawn_total"]
                - pools["pending_withdrawal"]
            )
            # 穿仓欠款期间或冻结超额时 available_balance 不可为负
            available = max(ZERO, raw_avail)
            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": as_of_iso,
                "pending_balance": fmt_money(pools["pending_balance"], decimals),
                "settled_balance": fmt_money(pools["settled_balance"], decimals),
                "frozen_balance": fmt_money(pools["frozen_balance"], decimals),
                "debt_balance": fmt_money(pools["debt_balance"], decimals),
                "withdrawn_total": fmt_money(pools["withdrawn_total"], decimals),
                "pending_withdrawal": fmt_money(pools["pending_withdrawal"], decimals),
                "available_balance": fmt_money(available, decimals),
            }
        finally:
            conn.close()
