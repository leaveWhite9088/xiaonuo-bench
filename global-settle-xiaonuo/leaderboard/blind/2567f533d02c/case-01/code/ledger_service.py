# -*- coding: utf-8 -*-
"""追加式总账分录写入、担保期释放、多资金池余额/冻结/欠款计算、主动追偿与订单解释服务。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from decimal_utils import ZERO, ValidationError, fmt_fx, fmt_money, iso_key
from org_service import can_actor_view_entity, can_actor_view_order, get_pending_owner_override_map, resolve_store_hierarchy
from rule_service import get_currency_decimals


def append_ledger_entry(
    conn: sqlite3.Connection,
    *,
    order_id: str,
    entry_type: str,
    period: str,
    currency: str,
    merchant_id: str,
    agent_id: str,
    rider_id: str | None,
    splits: dict[str, str],
    occurred_at: str,
    occurred_at_key: str,
    recorded_at: str,
    recorded_at_key: str,
    explanation: str,
    affects_pending: bool = True,
    store_id: str | None = None,
    category_tax_deltas: dict[str, str] | None = None,
    commission_base_delta: str = "0",
    platform_comm_delta: str = "0",
    agent_comm_delta: str = "0",
    origin_period: str | None = None,
    country: str | None = None,
) -> str:
    """向不可篡改总账追加一条分录（插入后用自增 seq 生成全局唯一 entry_id）。"""
    tmp_id = f"__PENDING__{order_id}_{entry_type}_{occurred_at_key}_{recorded_at_key}_{id(splits)}"
    cur = conn.execute(
        """
        INSERT INTO ledger_entries(
            entry_id, order_id, entry_type, period, currency,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            occurred_at, occurred_at_key, recorded_at, recorded_at_key,
            explanation, affects_pending,
            store_id, category_tax_delta_json, commission_base_delta,
            platform_comm_delta, agent_comm_delta, origin_period, country
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tmp_id,
            order_id,
            entry_type,
            period,
            currency,
            merchant_id,
            agent_id,
            rider_id,
            splits["merchant_net"],
            splits["platform_net"],
            splits["agent_net"],
            splits["rider_net"],
            splits["tax_amount"],
            splits["customer_paid"],
            occurred_at,
            occurred_at_key,
            recorded_at,
            recorded_at_key,
            explanation,
            1 if affects_pending else 0,
            store_id,
            json.dumps(category_tax_deltas or {}, ensure_ascii=False),
            commission_base_delta,
            platform_comm_delta,
            agent_comm_delta,
            origin_period or period,
            country.upper() if country else None,
        ),
    )
    seq = int(cur.lastrowid)
    entry_id = f"LE_{seq:06d}"
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (entry_id, seq))
    return entry_id


def compute_entity_frozen(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    *,
    as_of_key: str | None = None,
) -> Decimal:
    """计算实体在争议仲裁中当前被冻结的金额总和（支持 as_of 时点还原）。"""
    if as_of_key is not None:
        rows = conn.execute(
            """
            SELECT initial_freeze_amount
            FROM disputes
            WHERE merchant_id = ?
              AND currency = ?
              AND open_recorded_at_key <= ?
              AND (resolve_recorded_at_key IS NULL OR resolve_recorded_at_key > ?)
            """,
            (entity_id, currency, as_of_key, as_of_key),
        ).fetchall()
        return sum((Decimal(r["initial_freeze_amount"]) for r in rows), ZERO)

    rows = conn.execute(
        """
        SELECT frozen_amount
        FROM disputes
        WHERE merchant_id = ?
          AND currency = ?
          AND status = 'OPEN'
        """,
        (entity_id, currency),
    ).fetchall()
    return sum((Decimal(r["frozen_amount"]) for r in rows), ZERO)


def compute_entity_balances_in_tx(
    conn: sqlite3.Connection,
    entity_id: str,
    currency: str,
    *,
    as_of_key: str | None = None,
) -> dict[str, Decimal]:
    """在当前数据库连接/事务内精确汇总实体各资金池（含冻结、提现冻结/已提现、承债过户与穿仓欠款）。"""
    pending_override = get_pending_owner_override_map(conn, as_of_key=as_of_key)

    if entity_id in {"PLATFORM", "TAX"}:
        role_filter = ""
        role_params: list[Any] = []
    else:
        assumed_oids = [oid for oid, (nm, na, _) in pending_override.items() if nm == entity_id or na == entity_id]
        if assumed_oids:
            placeholders = ",".join("?" for _ in assumed_oids)
            role_filter = f"AND (l.merchant_id = ? OR l.agent_id = ? OR l.rider_id = ? OR l.order_id IN ({placeholders}))"
            role_params = [entity_id, entity_id, entity_id, *assumed_oids]
        else:
            role_filter = "AND (l.merchant_id = ? OR l.agent_id = ? OR l.rider_id = ?)"
            role_params = [entity_id, entity_id, entity_id]

    rec_filter = "AND l.recorded_at_key <= ?" if as_of_key is not None else ""
    rec_params: list[Any] = [as_of_key] if as_of_key is not None else []

    rows = conn.execute(
        f"""
        SELECT l.order_id, l.merchant_id, l.agent_id, l.rider_id,
               l.merchant_delta, l.platform_delta, l.agent_delta, l.rider_delta, l.tax_delta,
               l.affects_pending, l.recorded_at_key,
               r.order_id AS released_order_id
        FROM ledger_entries l
        LEFT JOIN settlement_release_items r
          ON r.order_id = l.order_id
         AND (? IS NULL OR r.recorded_at_key <= ?)
        WHERE l.currency = ?
          {rec_filter}
          {role_filter}
        """,
        [as_of_key, as_of_key, currency, *rec_params, *role_params],
    ).fetchall()

    pending = ZERO
    settled = ZERO
    for row in rows:
        eff_m = row["merchant_id"]
        eff_a = row["agent_id"]
        oid = row["order_id"]
        if oid in pending_override and int(row["affects_pending"]) == 1:
            nm, na, trf_rec_key = pending_override[oid]
            if row["recorded_at_key"] <= trf_rec_key:
                eff_m, eff_a = nm, na

        delta = ZERO
        if entity_id == "PLATFORM":
            delta += Decimal(row["platform_delta"])
        elif entity_id == "TAX":
            delta += Decimal(row["tax_delta"])
        else:
            if eff_m == entity_id:
                delta += Decimal(row["merchant_delta"])
            if eff_a == entity_id:
                delta += Decimal(row["agent_delta"])
            if row["rider_id"] == entity_id:
                delta += Decimal(row["rider_delta"])

        is_settled = (row["released_order_id"] is not None) or (int(row["affects_pending"]) == 0)
        if is_settled:
            settled += delta
        else:
            pending += delta

    frozen = compute_entity_frozen(conn, entity_id, currency, as_of_key=as_of_key)

    # 汇总提现冻结与已核销提现（支持 as_of 时点还原）
    w_clauses = ["entity_id = ?", "currency = ?"]
    w_params: list[Any] = [entity_id, currency]
    if as_of_key is not None:
        w_clauses.append("recorded_at_key <= ?")
        w_params.append(as_of_key)
    w_rows = conn.execute(
        f"SELECT amount, status, reconciled_at_key, returned_at_key FROM withdrawals WHERE {' AND '.join(w_clauses)}",
        w_params,
    ).fetchall()

    withdrawn_total = ZERO
    pending_withdrawal = ZERO
    for w in w_rows:
        amt = Decimal(w["amount"])
        if as_of_key is not None:
            if w["returned_at_key"] and w["returned_at_key"] <= as_of_key:
                continue
            if w["reconciled_at_key"] and w["reconciled_at_key"] <= as_of_key:
                withdrawn_total += amt
            else:
                pending_withdrawal += amt
        else:
            if w["status"] == "RECONCILED":
                withdrawn_total += amt
            elif w["status"] == "PENDING":
                pending_withdrawal += amt

    net_settled = settled - withdrawn_total - pending_withdrawal
    if net_settled < ZERO:
        debt = -net_settled
        available = ZERO
    else:
        debt = ZERO
        available = max(ZERO, net_settled - frozen)

    return {
        "pending_balance": pending,
        "settled_balance": settled,
        "frozen_balance": frozen,
        "debt_balance": debt,
        "withdrawn_total": withdrawn_total,
        "pending_withdrawal": pending_withdrawal,
        "available_balance": available,
    }


def release_settlements(db_manager, payload: dict) -> tuple[int, dict]:
    release_id = str(payload.get("release_id") or "").strip()
    country = str(payload.get("country") or "").strip().upper()
    release_until = payload.get("release_until")
    recorded_at = payload.get("recorded_at") or release_until

    if not release_id or not country:
        return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}
    try:
        until_key = iso_key(release_until, "release_until")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT release_id, released_orders_count FROM settlement_releases WHERE release_id = ?",
            (release_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "release_id": existing["release_id"],
                "released_orders_count": int(existing["released_orders_count"]),
            }

        eligible = conn.execute(
            """
            SELECT order_id
            FROM orders
            WHERE country = ?
              AND funds_stage = 'PENDING'
              AND status IN ('COMPLETED', 'CANCELLED')
              AND release_eligible_at_key IS NOT NULL
              AND release_eligible_at_key <= ?
            ORDER BY release_eligible_at_key ASC, order_id ASC
            """,
            (country, until_key),
        ).fetchall()

        count = len(eligible)
        for row in eligible:
            oid = row["order_id"]
            conn.execute("UPDATE orders SET funds_stage = 'RELEASED' WHERE order_id = ?", (oid,))
            conn.execute(
                """
                INSERT OR IGNORE INTO settlement_release_items(
                    release_id, order_id, released_at, released_at_key, recorded_at_key
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (release_id, oid, str(recorded_at), rec_key, rec_key),
            )

        conn.execute(
            """
            INSERT INTO settlement_releases(
                release_id, country, release_until, release_until_key,
                recorded_at, recorded_at_key, released_orders_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (release_id, country, str(release_until), until_key, str(recorded_at), rec_key, count),
        )

    return 200, {
        "ok": True,
        "release_id": release_id,
        "released_orders_count": count,
    }


def clawback_debt(db_manager, payload: dict) -> tuple[int, dict]:
    """#24 穿仓欠款主动追偿：提前释放商家已满担保期的待结算单并冲抵 debt_balance。"""
    clawback_id = str(payload.get("clawback_id") or "").strip()
    merchant_id = str(payload.get("merchant_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    recorded_at = payload.get("recorded_at")

    if not clawback_id or not merchant_id or not currency:
        return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}
    try:
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT * FROM debt_clawbacks WHERE clawback_id = ?",
            (clawback_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "clawback_id": existing["clawback_id"],
                "merchant_id": existing["merchant_id"],
                "recovered_amount": existing["recovered_amount"],
                "remaining_debt": existing["remaining_debt"],
            }

        decimals = get_currency_decimals(conn, currency)
        before = compute_entity_balances_in_tx(conn, merchant_id, currency)
        debt_before = before["debt_balance"]

        released_count = 0
        if debt_before > ZERO:
            eligible = conn.execute(
                """
                SELECT order_id
                FROM orders
                WHERE COALESCE(liability_merchant_id, merchant_id) = ?
                  AND settlement_currency = ?
                  AND funds_stage = 'PENDING'
                  AND status IN ('COMPLETED', 'CANCELLED')
                  AND release_eligible_at_key IS NOT NULL
                  AND release_eligible_at_key <= ?
                ORDER BY release_eligible_at_key ASC, order_id ASC
                """,
                (merchant_id, currency, rec_key),
            ).fetchall()
            for row in eligible:
                oid = row["order_id"]
                conn.execute("UPDATE orders SET funds_stage = 'RELEASED' WHERE order_id = ?", (oid,))
                conn.execute(
                    """
                    INSERT OR IGNORE INTO settlement_release_items(
                        release_id, order_id, released_at, released_at_key, recorded_at_key
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (f"CLAW_{clawback_id}", oid, str(recorded_at), rec_key, rec_key),
                )
                released_count += 1

        after = compute_entity_balances_in_tx(conn, merchant_id, currency)
        debt_after = after["debt_balance"]
        recovered = max(ZERO, debt_before - debt_after)

        rec_str = fmt_money(recovered, decimals)
        rem_str = fmt_money(debt_after, decimals)
        conn.execute(
            """
            INSERT INTO debt_clawbacks(
                clawback_id, merchant_id, currency, recovered_amount,
                remaining_debt, released_orders_count, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (clawback_id, merchant_id, currency, rec_str, rem_str, released_count, str(recorded_at), rec_key),
        )

    return 200, {
        "ok": True,
        "clawback_id": clawback_id,
        "merchant_id": merchant_id,
        "recovered_amount": rec_str,
        "remaining_debt": rem_str,
    }


def get_account_balance(db_manager, entity_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    currency = str(query.get("currency") or "").strip().upper()
    as_of_raw = query.get("as_of")
    if not currency:
        return 400, {"ok": False, "error": "MISSING_CURRENCY"}
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        if not can_actor_view_entity(conn, actor_id, entity_id, as_of_key=as_of_key):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        decimals = get_currency_decimals(conn, currency)
        bal = compute_entity_balances_in_tx(conn, entity_id, currency, as_of_key=as_of_key)

        return 200, {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": as_of_raw if as_of_raw else None,
            "pending_balance": fmt_money(bal["pending_balance"], decimals),
            "settled_balance": fmt_money(bal["settled_balance"], decimals),
            "frozen_balance": fmt_money(bal["frozen_balance"], decimals),
            "debt_balance": fmt_money(bal["debt_balance"], decimals),
            "withdrawn_total": fmt_money(bal["withdrawn_total"], decimals),
            "pending_withdrawal": fmt_money(bal["pending_withdrawal"], decimals),
            "available_balance": fmt_money(bal["available_balance"], decimals),
        }


def explain_order(db_manager, order_id: str, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}
        if not can_actor_view_order(conn, actor_id, order, as_of_key=as_of_key):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        if as_of_key is not None and order["create_recorded_at_key"] > as_of_key:
            return 404, {"ok": False, "error": "ORDER_NOT_FOUND"}

        settlement_currency = order["settlement_currency"] or order["order_currency"]
        decimals = (
            int(order["currency_decimals"])
            if order["currency_decimals"] is not None
            else get_currency_decimals(conn, settlement_currency)
        )

        entry_clauses = ["order_id = ?"]
        entry_params: list[Any] = [order_id]
        if as_of_key is not None:
            entry_clauses.append("recorded_at_key <= ?")
            entry_params.append(as_of_key)

        entries_rows = conn.execute(
            f"""
            SELECT *
            FROM ledger_entries
            WHERE {' AND '.join(entry_clauses)}
            ORDER BY seq ASC
            """,
            entry_params,
        ).fetchall()

        ledger_entries: list[dict[str, Any]] = []
        tot_m = ZERO
        tot_p = ZERO
        tot_a = ZERO
        tot_r = ZERO
        tot_t = ZERO
        tot_c = ZERO
        for er in entries_rows:
            tot_m += Decimal(er["merchant_delta"])
            tot_p += Decimal(er["platform_delta"])
            tot_a += Decimal(er["agent_delta"])
            tot_r += Decimal(er["rider_delta"])
            tot_t += Decimal(er["tax_delta"])
            tot_c += Decimal(er["customer_cash_delta"])
            ledger_entries.append(
                {
                    "entry_id": er["entry_id"],
                    "order_id": er["order_id"],
                    "entry_type": er["entry_type"],
                    "period": er["period"],
                    "currency": er["currency"],
                    "merchant_id": er["merchant_id"],
                    "agent_id": er["agent_id"],
                    "rider_id": er["rider_id"],
                    "merchant_delta": er["merchant_delta"],
                    "platform_delta": er["platform_delta"],
                    "agent_delta": er["agent_delta"],
                    "rider_delta": er["rider_delta"],
                    "tax_delta": er["tax_delta"],
                    "customer_cash_delta": er["customer_cash_delta"],
                    "occurred_at": er["occurred_at"],
                    "recorded_at": er["recorded_at"],
                    "explanation": er["explanation"],
                }
            )

        if as_of_key is not None:
            if order["settled_recorded_at_key"] and order["settled_recorded_at_key"] <= as_of_key:
                status = order["status"]
                rel = conn.execute(
                    "SELECT 1 FROM settlement_release_items WHERE order_id = ? AND recorded_at_key <= ?",
                    (order_id, as_of_key),
                ).fetchone()
                is_zero = (
                    tot_m == ZERO and tot_p == ZERO and tot_a == ZERO and tot_r == ZERO and tot_t == ZERO and tot_c == ZERO
                )
                funds_stage = "RELEASED" if (rel or is_zero) else "PENDING"
            else:
                status = "CREATED"
                funds_stage = "UNSETTLED"
        else:
            status = order["status"]
            funds_stage = order["funds_stage"]

        try:
            cur_merchant, cur_agent = resolve_store_hierarchy(
                conn,
                order["store_id"],
                effective_at_key=as_of_key,
                as_of_key=as_of_key,
            )
        except ValidationError:
            cur_merchant, cur_agent = order["merchant_id"], order["agent_id"]

        fx_val = Decimal(order["fx_rate"]) if order["fx_rate"] else Decimal("1")
        tax_breakdown = json.loads(order["tax_breakdown_json"] or "{}") if status != "CREATED" else {}

        return 200, {
            "ok": True,
            "order_id": order["order_id"],
            "status": status,
            "funds_stage": funds_stage,
            "as_of": as_of_raw if as_of_raw else None,
            "settlement_currency": settlement_currency,
            "fx_rate_used": fmt_fx(fx_val),
            "rule_id_used": order["rule_id_used"] if status != "CREATED" else None,
            "attribution": {
                "store_id": order["store_id"],
                "merchant_id_at_occurrence": order["merchant_id"],
                "agent_id_at_occurrence": order["agent_id"],
                "current_merchant_id": cur_merchant,
                "current_agent_id": cur_agent,
            },
            "tax_breakdown": tax_breakdown,
            "net_splits": {
                "customer_paid": fmt_money(tot_c, decimals),
                "merchant_net": fmt_money(tot_m, decimals),
                "platform_net": fmt_money(tot_p, decimals),
                "agent_net": fmt_money(tot_a, decimals),
                "rider_net": fmt_money(tot_r, decimals),
                "tax_amount": fmt_money(tot_t, decimals),
            },
            "ledger_entries": ledger_entries,
        }
