# -*- coding: utf-8 -*-
"""FX rates, store M&A ownership transfers, withdrawals, bank reconciliation, and bank returns."""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from ledger import add_ledger_entry, get_account_balance, get_currency_decimals
from money import D, fmt_amount, iso_le, parse_iso, period_of, q_amount
from orgs import get_org_snapshot


def upsert_fx_rate(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    base = payload.get("base_currency")
    quote = payload.get("quote_currency")
    rate_raw = payload.get("rate")
    spread_bps = int(payload.get("spread_bps", 0))
    effective_date = payload.get("effective_date")
    recorded_at = payload.get("recorded_at") or (f"{effective_date}T00:00:00Z" if effective_date else "")

    if not base or not quote or rate_raw is None or not effective_date:
        return 400, {"ok": False, "error": "INVALID_FX_PAYLOAD"}

    try:
        r_val = D(rate_raw)
        if r_val <= 0:
            return 400, {"ok": False, "error": "INVALID_FX_RATE"}
    except ValueError:
        return 400, {"ok": False, "error": "INVALID_FX_RATE"}

    conn.execute(
        """
        INSERT INTO fx_rates (base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (base, quote, str(rate_raw), spread_bps, effective_date, recorded_at),
    )
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": effective_date,
    }


def lookup_fx_rate(
    conn: sqlite3.Connection,
    base: str,
    quote: str,
    date_str: str,
    as_of: str | None = None,
) -> dict[str, Any] | None:
    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": date_str,
            "rate": Decimal("1.0000"),
            "spread_bps": 0,
            "effective_rate_after_spread": Decimal("1.0000"),
        }

    rows = conn.execute(
        """
        SELECT * FROM fx_rates
        WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?
        ORDER BY effective_date ASC, recorded_at ASC, id ASC
        """,
        (base, quote, date_str),
    ).fetchall()

    as_of_dt = parse_iso(as_of) if as_of else None
    matched = None
    for r in rows:
        if as_of_dt is not None:
            rec_dt = parse_iso(r["recorded_at"])
            if rec_dt is not None and rec_dt > as_of_dt:
                continue
        matched = r

    if matched is None:
        return None

    rate = D(matched["rate"])
    bps = int(matched["spread_bps"])
    eff_rate = q_amount(rate * (Decimal("1") - Decimal(bps) / Decimal("10000")), 4)
    return {
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": matched["effective_date"],
        "rate": rate,
        "spread_bps": bps,
        "effective_rate_after_spread": eff_rate,
    }


def get_fx_quote(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
    base = query.get("base")
    quote = query.get("quote")
    date_str = query.get("date")
    as_of = query.get("as_of")
    if not base or not quote or not date_str:
        return 400, {"ok": False, "error": "MISSING_PARAMS"}

    fx = lookup_fx_rate(conn, base, quote, date_str, as_of=as_of)
    if fx is None:
        return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}

    return 200, {
        "ok": True,
        "base_currency": fx["base_currency"],
        "quote_currency": fx["quote_currency"],
        "effective_date": fx["effective_date"],
        "rate": fmt_amount(fx["rate"], 4),
        "spread_bps": fx["spread_bps"],
        "effective_rate_after_spread": fmt_amount(fx["effective_rate_after_spread"], 4),
    }


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    transfer_id = payload.get("transfer_id")
    new_merchant_id = payload.get("new_merchant_id")
    transfer_mode = payload.get("transfer_mode")
    effective_from = payload.get("effective_from")
    recorded_at = payload.get("recorded_at") or effective_from

    if (
        not transfer_id
        or not new_merchant_id
        or transfer_mode not in ("CLEAN_CUTOFF", "ASSUME_LIABILITIES")
        or not effective_from
    ):
        return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}

    existing = conn.execute(
        "SELECT transfer_id, store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "transfer_id": existing["transfer_id"],
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
        }

    nodes = get_org_snapshot(conn, as_of=recorded_at)
    store_node = nodes.get(store_id)
    new_merch_node = nodes.get(new_merchant_id)
    old_merchant_id = store_node["parent_id"] if store_node else None
    new_agent_id = new_merch_node["parent_id"] if new_merch_node else None
    country = (store_node or new_merch_node or {}).get("country")

    # Record org hierarchy change
    conn.execute(
        """
        INSERT OR IGNORE INTO org_changes
            (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)
        """,
        (
            f"TRF_ORG_{transfer_id}",
            store_id,
            new_merchant_id,
            country,
            effective_from,
            recorded_at,
            json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}),
        ),
    )

    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, new_merchant_id, new_agent_id,
            transfer_mode, effective_from, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (transfer_id, store_id, old_merchant_id, new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at),
    )

    if transfer_mode == "ASSUME_LIABILITIES":
        # Pending orders & their pending ledger entries transfer to new_merchant_id / new_agent_id
        pending_orders = conn.execute(
            "SELECT order_id FROM orders WHERE store_id = ? AND funds_stage = 'PENDING'",
            (store_id,),
        ).fetchall()
        for po in pending_orders:
            conn.execute(
                "UPDATE orders SET merchant_id = ?, agent_id = ? WHERE order_id = ?",
                (new_merchant_id, new_agent_id, po["order_id"]),
            )
            conn.execute(
                "UPDATE ledger_entries SET merchant_id = ?, agent_id = ? WHERE order_id = ? AND funds_stage = 'PENDING'",
                (new_merchant_id, new_agent_id, po["order_id"]),
            )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }


def _find_subset_match(
    pending_wds: list[sqlite3.Row],
    target: Decimal,
) -> list[sqlite3.Row] | None:
    """Deterministic subset-sum search over PENDING withdrawals ordered by requested_at."""
    n = len(pending_wds)
    if n == 0:
        return None
    amounts = [D(w["payout_amount"]) for w in pending_wds]

    # Fast exact single match first
    for i, a in enumerate(amounts):
        if a == target:
            return [pending_wds[i]]

    # DFS with pruning (deterministic order)
    result: list[int] | None = None

    def dfs(idx: int, cur_sum: Decimal, chosen: list[int]) -> bool:
        nonlocal result
        if cur_sum == target and chosen:
            result = list(chosen)
            return True
        if idx >= n or cur_sum > target:
            return False
        # Include idx
        chosen.append(idx)
        if dfs(idx + 1, cur_sum + amounts[idx], chosen):
            return True
        chosen.pop()
        # Exclude idx
        return dfs(idx + 1, cur_sum, chosen)

    if dfs(0, Decimal("0"), []) and result is not None:
        return [pending_wds[i] for i in result]
    return None


def _try_match_statement(
    conn: sqlite3.Connection,
    stmt: dict[str, Any],
    recorded_at: str,
) -> tuple[str, list[str]]:
    """Attempt to match a bank statement against PENDING withdrawals.

    Returns (status, matched_withdrawal_ids).
    """
    entity_id = stmt["entity_id"]
    currency = stmt["currency"]
    target = D(stmt["paid_amount"]) + D(stmt.get("bank_fee") or "0")
    explicit_ids = stmt.get("withdrawal_ids") or []

    if explicit_ids:
        placeholders = ",".join("?" for _ in explicit_ids)
        rows = conn.execute(
            f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders})",
            tuple(explicit_ids),
        ).fetchall()
        if len(rows) < len(explicit_ids):
            return "UNMATCHED", []
        if any(r["status"] != "PENDING" for r in rows):
            return "MISMATCH", []
        total_payout = sum((D(r["payout_amount"]) for r in rows), Decimal("0"))
        if total_payout == target:
            for r in rows:
                conn.execute(
                    "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                    (recorded_at, r["withdrawal_id"]),
                )
            return "MATCHED", list(explicit_ids)
        return "MISMATCH", []
    else:
        pending_wds = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_at ASC, withdrawal_id ASC
            """,
            (entity_id, currency),
        ).fetchall()
        matched = _find_subset_match(pending_wds, target)
        if matched:
            m_ids = [r["withdrawal_id"] for r in matched]
            for mid in m_ids:
                conn.execute(
                    "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                    (recorded_at, mid),
                )
            return "MATCHED", m_ids
        return "UNMATCHED", []


def _retry_unmatched_statements(conn: sqlite3.Connection, entity_id: str, payout_currency: str, recorded_at: str) -> None:
    unmatched = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
        ORDER BY paid_at ASC, bank_txn_id ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()
    for u in unmatched:
        stmt_dict = {
            "entity_id": u["entity_id"],
            "currency": u["currency"],
            "paid_amount": u["paid_amount"],
            "bank_fee": u["bank_fee"],
            "withdrawal_ids": json.loads(u["withdrawal_ids_json"] or "[]"),
        }
        st, matched_ids = _try_match_statement(conn, stmt_dict, recorded_at)
        if st != "UNMATCHED":
            conn.execute(
                "UPDATE bank_statements SET status = ?, matched_withdrawal_ids_json = ? WHERE bank_txn_id = ?",
                (st, json.dumps(matched_ids), u["bank_txn_id"]),
            )


def request_withdrawal(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    withdrawal_id = payload.get("withdrawal_id")
    entity_id = payload.get("entity_id")
    amount_raw = payload.get("amount")
    currency = payload.get("currency")
    payout_currency = payload.get("payout_currency") or currency
    requested_at = payload.get("requested_at")
    recorded_at = payload.get("recorded_at") or requested_at

    if not withdrawal_id or not entity_id or amount_raw is None or not currency or not requested_at:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}

    try:
        amount = D(amount_raw)
    except ValueError:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}
    if amount <= 0:
        return 400, {"ok": False, "error": "NON_POSITIVE_AMOUNT"}

    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "withdrawal_id": existing["withdrawal_id"],
            "duplicate": True,
            "status": existing["status"],
            "amount": existing["amount"],
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": existing["payout_amount"],
        }

    decimals = get_currency_decimals(conn, currency)
    payout_decimals = get_currency_decimals(conn, payout_currency)
    amount = q_amount(amount, decimals)

    _, bal = get_account_balance(conn, entity_id, {"currency": currency}, "HQ")
    if D(bal["debt_balance"]) > 0:
        return 409, {"ok": False, "error": "OUTSTANDING_DEBT", "debt_balance": bal["debt_balance"]}
    if amount > D(bal["available_balance"]):
        return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE", "available_balance": bal["available_balance"]}

    if payout_currency == currency:
        fx_rate_used = Decimal("1.0000")
        payout_amount = q_amount(amount, payout_decimals)
    else:
        fx = lookup_fx_rate(conn, currency, payout_currency, requested_at[:10], as_of=recorded_at)
        if fx is None:
            return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
        fx_rate_used = fx["effective_rate_after_spread"]
        payout_amount = q_amount(amount * fx_rate_used, payout_decimals)

    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, payout_currency,
            payout_amount, fx_rate_used, status, requested_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            fmt_amount(amount, decimals),
            currency,
            payout_currency,
            fmt_amount(payout_amount, payout_decimals),
            fmt_amount(fx_rate_used, 4),
            requested_at,
            recorded_at,
        ),
    )

    # Retry any out-of-order UNMATCHED bank statements
    _retry_unmatched_statements(conn, entity_id, payout_currency, recorded_at)

    row = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": row["status"] if row else "PENDING",
        "amount": fmt_amount(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_amount(payout_amount, payout_decimals),
    }


class BatchValidationError(ValueError):
    """Raised inside atomic bank statement import to trigger full transaction rollback."""


def import_bank_statements(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    batch_id = payload.get("batch_id")
    atomic = bool(payload.get("atomic", False))
    recorded_at = payload.get("recorded_at") or ""
    statements = payload.get("statements")

    if not batch_id or not isinstance(statements, list):
        return 400, {"ok": False, "error": "INVALID_BATCH_PAYLOAD"}

    results = []
    for s in statements:
        btx_id = s.get("bank_txn_id")
        entity_id = s.get("entity_id")
        currency = s.get("currency")
        paid_raw = s.get("paid_amount")
        fee_raw = s.get("bank_fee", "0")
        paid_at = s.get("paid_at") or recorded_at
        w_ids = s.get("withdrawal_ids") or []

        try:
            paid_amt = D(paid_raw)
            fee_amt = D(fee_raw)
            if not btx_id or not entity_id or not currency or paid_amt < 0 or fee_amt < 0:
                raise ValueError("Invalid statement fields or negative amount")
        except ValueError as e:
            if atomic:
                raise BatchValidationError(str(e))
            results.append({"bank_txn_id": btx_id, "status": "MISMATCH", "matched_withdrawal_ids": []})
            continue

        existing = conn.execute(
            "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
            (btx_id,),
        ).fetchone()
        if existing:
            results.append(
                {
                    "bank_txn_id": btx_id,
                    "status": existing["status"],
                    "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
                }
            )
            continue

        decimals = get_currency_decimals(conn, currency)
        st, matched_ids = _try_match_statement(conn, s, recorded_at)

        conn.execute(
            """
            INSERT INTO bank_statements (
                bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                paid_at, withdrawal_ids_json, matched_withdrawal_ids_json, status, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                btx_id,
                batch_id,
                entity_id,
                currency,
                fmt_amount(paid_amt, decimals),
                fmt_amount(fee_amt, decimals),
                paid_at,
                json.dumps(w_ids),
                json.dumps(matched_ids),
                st,
                recorded_at,
            ),
        )
        results.append(
            {
                "bank_txn_id": btx_id,
                "status": st,
                "matched_withdrawal_ids": matched_ids,
            }
        )

    return 200, {"ok": True, "batch_id": batch_id, "results": results}


def process_bank_return(conn: sqlite3.Connection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return_id = payload.get("return_id")
    withdrawal_id = payload.get("withdrawal_id")
    return_fee_raw = payload.get("return_fee", "0")
    reason = payload.get("reason") or ""
    returned_at = payload.get("returned_at")
    recorded_at = payload.get("recorded_at") or returned_at

    if not return_id or not withdrawal_id or not returned_at:
        return 400, {"ok": False, "error": "INVALID_RETURN_PAYLOAD"}

    existing = conn.execute(
        "SELECT return_id, withdrawal_id, return_fee FROM bank_returns WHERE return_id = ?",
        (return_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "return_id": existing["return_id"],
            "withdrawal_id": existing["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": existing["return_fee"],
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if wd is None:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

    currency = wd["currency"]
    decimals = get_currency_decimals(conn, currency)
    fee = q_amount(D(return_fee_raw), decimals)
    entity_id = wd["entity_id"]

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED', returned_at = ? WHERE withdrawal_id = ?",
        (recorded_at, withdrawal_id),
    )

    # Determine whether entity is merchant, agent, or rider
    nodes = get_org_snapshot(conn, as_of=recorded_at)
    node = nodes.get(entity_id)
    m_id = a_id = r_id = None
    m_delta = a_delta = r_delta = p_delta = Decimal("0")
    if node and node["node_type"] == "AGENT":
        a_id = entity_id
        a_delta = -fee
    elif node and node["node_type"] == "MERCHANT":
        m_id = entity_id
        m_delta = -fee
    else:
        # Check if rider
        r_row = conn.execute("SELECT rider_id FROM rider_profiles WHERE rider_id = ? LIMIT 1", (entity_id,)).fetchone()
        if r_row:
            r_id = entity_id
            r_delta = -fee
        else:
            m_id = entity_id
            m_delta = -fee

    if fee > 0:
        add_ledger_entry(
            conn,
            order_id=None,
            entry_type="BANK_RETURN_FEE",
            period=period_of(returned_at),
            currency=currency,
            decimals=decimals,
            merchant_id=m_id,
            agent_id=a_id,
            rider_id=r_id,
            merchant_delta=m_delta,
            platform_delta=p_delta,
            agent_delta=a_delta,
            rider_delta=r_delta,
            tax_delta=Decimal("0"),
            customer_cash_delta=-fee,
            funds_stage="RELEASED",
            occurred_at=returned_at,
            recorded_at=recorded_at,
            explanation=f"Bank return fee {return_id} for {withdrawal_id}: {reason}",
        )

    conn.execute(
        """
        INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (return_id, withdrawal_id, fmt_amount(fee, decimals), reason, returned_at, recorded_at),
    )

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_amount(fee, decimals),
    }
