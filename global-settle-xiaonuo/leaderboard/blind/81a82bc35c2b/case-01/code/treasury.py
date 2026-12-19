# -*- coding: utf-8 -*-
"""Store M&A transfer, withdrawals, bank statement auto-reconciliation, and bank returns."""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from fx import lookup_fx_rate
from ledger import append_ledger_entry, get_account_balance
from money import (
    ZERO,
    fmt_money,
    fmt_rate,
    json_dumps,
    json_loads,
    normalize_iso,
    parse_decimal,
    period_of,
    quantize_money,
)
from orgs import get_org_node, get_store_attribution
from periods import resolve_open_period


def _ccy_decimals(conn, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
        (currency,),
    ).fetchone()
    if row is not None:
        return int(row[0])
    return 0 if currency.upper() in ("JPY", "KRW", "VND") else 2


def transfer_store(conn, store_id: str, payload: dict) -> tuple[int, dict]:
    transfer_id = str(payload.get("transfer_id") or "").strip()
    new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
    mode = str(payload.get("transfer_mode") or "CLEAN_CUTOFF").strip().upper()
    if not transfer_id or not new_merchant_id or mode not in ("CLEAN_CUTOFF", "ASSUME_LIABILITIES"):
        return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}

    existing = conn.execute("SELECT * FROM store_transfers WHERE transfer_id = ?", (transfer_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
            "duplicate": True,
        }

    eff_from = normalize_iso(payload.get("effective_from")) or "2026-01-01T00:00:00Z"
    rec = normalize_iso(payload.get("recorded_at")) or eff_from

    old_m, old_a = get_store_attribution(conn, store_id, at=eff_from)
    new_merch_node = get_org_node(conn, new_merchant_id, at=eff_from)
    new_a = new_merch_node["parent_id"] if new_merch_node else old_a
    country = new_merch_node["country"] if new_merch_node else None
    if not country:
        st_node = get_org_node(conn, store_id)
        country = st_node["country"] if st_node else None

    conn.execute(
        """
        INSERT INTO store_transfers(
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (transfer_id, store_id, old_m, old_a, new_merchant_id, new_a, mode, eff_from, rec),
    )

    # Update org tree from effective_from onward
    conn.execute(
        """
        INSERT OR IGNORE INTO org_changes(change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, 'STORE', ?, ?, ?, ?, '{}')
        """,
        (f"TRF_ORG_{transfer_id}", store_id, new_merchant_id, country, eff_from, rec),
    )

    if mode == "ASSUME_LIABILITIES":
        # Preserve original attribution in orig_merchant_id / orig_agent_id before reassigning pending orders
        pending_orders = conn.execute(
            """
            SELECT order_id, merchant_id, agent_id, orig_merchant_id, orig_agent_id
            FROM orders
            WHERE store_id = ? AND funds_stage = 'PENDING' AND ordered_at < ?
            """,
            (store_id, eff_from),
        ).fetchall()
        for po in pending_orders:
            orig_m = po["orig_merchant_id"] or po["merchant_id"]
            orig_a = po["orig_agent_id"] or po["agent_id"]
            conn.execute(
                """
                UPDATE orders SET orig_merchant_id = ?, orig_agent_id = ?, merchant_id = ?, agent_id = ?
                WHERE order_id = ?
                """,
                (orig_m, orig_a, new_merchant_id, new_a, po["order_id"]),
            )
            conn.execute(
                "UPDATE ledger_entries SET merchant_id = ?, agent_id = ? WHERE order_id = ?",
                (new_merchant_id, new_a, po["order_id"]),
            )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": mode,
    }


def _find_subset_match(pending_rows: list[Any], target: Decimal) -> list[Any] | None:
    """Deterministic DFS subset sum over pending withdrawals ordered by requested_at ASC."""
    items = [(r, parse_decimal(r["payout_amount"], ZERO) or ZERO) for r in pending_rows]
    # Fast exact single match check
    for r, amt in items:
        if amt == target:
            return [r]
    if len(items) > 25:
        items = items[:25]

    found: list[Any] | None = None

    def dfs(idx: int, rem: Decimal, picked: list[Any]) -> bool:
        nonlocal found
        if rem == ZERO and picked:
            found = list(picked)
            return True
        if idx >= len(items) or rem < ZERO:
            return False
        r, amt = items[idx]
        if amt <= rem:
            picked.append(r)
            if dfs(idx + 1, rem - amt, picked):
                return True
            picked.pop()
        return dfs(idx + 1, rem, picked)

    dfs(0, target, [])
    return found


def _try_reconcile_statement(
    conn, stmt_row, recorded_at: str
) -> tuple[str, list[str]]:
    entity_id = stmt_row["entity_id"]
    ccy = stmt_row["currency"]
    decimals = _ccy_decimals(conn, ccy)
    paid = parse_decimal(stmt_row["paid_amount"], ZERO) or ZERO
    fee = parse_decimal(stmt_row["bank_fee"], ZERO) or ZERO
    total_bank = quantize_money(paid + fee, decimals)
    req_ids = json_loads(stmt_row["withdrawal_ids_json"], []) or []

    if req_ids:
        wds = []
        for wid in req_ids:
            wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if wr is None:
                return "UNMATCHED", []
            wds.append(wr)
        if any(wr["status"] != "PENDING" for wr in wds):
            return "MISMATCH", []
        total_wd = sum((parse_decimal(wr["payout_amount"], ZERO) or ZERO for wr in wds), ZERO)
        if quantize_money(total_wd, decimals) == total_bank:
            for wr in wds:
                conn.execute(
                    "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                    (recorded_at, wr["withdrawal_id"]),
                )
            return "MATCHED", [wr["withdrawal_id"] for wr in wds]
        return "MISMATCH", []

    # Auto subset matching
    pending = conn.execute(
        """
        SELECT * FROM withdrawals
        WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
        ORDER BY requested_at ASC, seq ASC
        """,
        (entity_id, ccy),
    ).fetchall()
    matched = _find_subset_match(pending, total_bank)
    if matched:
        ids = [wr["withdrawal_id"] for wr in matched]
        for wid in ids:
            conn.execute(
                "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                (recorded_at, wid),
            )
        return "MATCHED", ids
    return "UNMATCHED", []


def request_withdrawal(conn, payload: dict) -> tuple[int, dict]:
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    currency = str(payload.get("currency") or "EUR").strip().upper()
    payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
    if not withdrawal_id or not entity_id:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}

    existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": True,
            "status": existing["status"],
            "amount": existing["amount"],
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": existing["payout_amount"],
        }

    decimals = _ccy_decimals(conn, currency)
    payout_decimals = _ccy_decimals(conn, payout_currency)
    amount = quantize_money(parse_decimal(payload.get("amount"), ZERO) or ZERO, decimals)
    if amount <= ZERO:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_AMOUNT"}

    requested_at = normalize_iso(payload.get("requested_at")) or "2026-01-01T00:00:00Z"
    recorded_at = normalize_iso(payload.get("recorded_at")) or requested_at

    _, bal = get_account_balance(conn, entity_id, {"currency": currency}, "HQ")
    debt = parse_decimal(bal["debt_balance"], ZERO) or ZERO
    avail = parse_decimal(bal["available_balance"], ZERO) or ZERO
    if debt > ZERO:
        return 409, {"ok": False, "error": "HAS_OUTSTANDING_DEBT", "debt_balance": bal["debt_balance"]}
    if amount > avail:
        return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE", "available_balance": bal["available_balance"]}

    if payout_currency == currency:
        fx_rate_used = "1.0000"
        spread_bps = 0
        payout_amount = quantize_money(amount, payout_decimals)
    else:
        fx = lookup_fx_rate(conn, currency, payout_currency, requested_at[:10])
        if fx is None:
            return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
        eff_rate = fx["effective_rate_after_spread"]
        fx_rate_used = fmt_rate(eff_rate, 4)
        spread_bps = int(fx["spread_bps"])
        payout_amount = quantize_money(amount * eff_rate, payout_decimals)

    conn.execute(
        """
        INSERT INTO withdrawals(
            withdrawal_id, entity_id, amount, currency, payout_currency, payout_amount,
            fx_rate_used, spread_bps_used, status, requested_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (
            withdrawal_id, entity_id, fmt_money(amount, decimals), currency,
            payout_currency, fmt_money(payout_amount, payout_decimals),
            fx_rate_used, spread_bps, requested_at, recorded_at,
        ),
    )

    # Trigger auto-matching for any previously staged UNMATCHED bank statements
    unmatched = conn.execute(
        "SELECT * FROM bank_statements WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED' ORDER BY seq ASC",
        (entity_id, payout_currency),
    ).fetchall()
    cur_status = "PENDING"
    for stmt in unmatched:
        new_st, matched_ids = _try_reconcile_statement(conn, stmt, recorded_at)
        if new_st == "MATCHED":
            conn.execute(
                "UPDATE bank_statements SET status = 'MATCHED', matched_withdrawal_ids_json = ? WHERE bank_txn_id = ?",
                (json_dumps(matched_ids), stmt["bank_txn_id"]),
            )
            if withdrawal_id in matched_ids:
                cur_status = "RECONCILED"

    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": cur_status,
        "amount": fmt_money(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_money(payout_amount, payout_decimals),
    }


def import_bank_statements(conn, payload: dict) -> tuple[int, dict]:
    batch_id = str(payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    recorded_at = normalize_iso(payload.get("recorded_at")) or "2026-01-01T00:00:00Z"
    stmts = payload.get("statements") or []
    results: list[dict[str, Any]] = []

    for s in stmts:
        btx_id = str(s.get("bank_txn_id") or "").strip()
        entity_id = str(s.get("entity_id") or "").strip()
        ccy = str(s.get("currency") or "EUR").strip().upper()
        decimals = _ccy_decimals(conn, ccy)
        if not btx_id or not entity_id:
            if atomic:
                raise ValueError("INVALID_BANK_STATEMENT_PAYLOAD")
            results.append({"bank_txn_id": btx_id, "status": "INVALID", "matched_withdrawal_ids": []})
            continue

        paid = parse_decimal(s.get("paid_amount"), None)
        fee = parse_decimal(s.get("bank_fee"), ZERO) or ZERO
        if paid is None or paid < ZERO or fee < ZERO:
            if atomic:
                return 400, {"ok": False, "error": "INVALID_STATEMENT_AMOUNT", "bank_txn_id": btx_id}
            results.append({"bank_txn_id": btx_id, "status": "INVALID", "matched_withdrawal_ids": []})
            continue

        existing = conn.execute("SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?", (btx_id,)).fetchone()
        if existing:
            results.append({
                "bank_txn_id": btx_id,
                "status": existing["status"],
                "matched_withdrawal_ids": json_loads(existing["matched_withdrawal_ids_json"], []) or [],
                "duplicate": True,
            })
            continue

        paid_at = normalize_iso(s.get("paid_at")) or recorded_at
        wd_ids = [str(x) for x in (s.get("withdrawal_ids") or [])]

        conn.execute(
            """
            INSERT INTO bank_statements(
                bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                paid_at, withdrawal_ids_json, matched_withdrawal_ids_json, status, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '[]', 'UNMATCHED', ?)
            """,
            (
                btx_id, batch_id, entity_id, ccy, fmt_money(paid, decimals), fmt_money(fee, decimals),
                paid_at, json_dumps(wd_ids), recorded_at,
            ),
        )
        stmt_row = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id = ?", (btx_id,)).fetchone()
        st_status, matched_ids = _try_reconcile_statement(conn, stmt_row, recorded_at)
        conn.execute(
            "UPDATE bank_statements SET status = ?, matched_withdrawal_ids_json = ? WHERE bank_txn_id = ?",
            (st_status, json_dumps(matched_ids), btx_id),
        )
        results.append({
            "bank_txn_id": btx_id,
            "status": st_status,
            "matched_withdrawal_ids": matched_ids,
        })

    return 200, {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
    }


def process_bank_return(conn, payload: dict) -> tuple[int, dict]:
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    reason = str(payload.get("reason") or "")
    if not return_id or not withdrawal_id:
        return 400, {"ok": False, "error": "INVALID_BANK_RETURN_PAYLOAD"}

    existing = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": existing["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": existing["return_fee"],
            "duplicate": True,
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if wd is None:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

    ccy = wd["currency"]
    decimals = _ccy_decimals(conn, ccy)
    return_fee = quantize_money(parse_decimal(payload.get("return_fee"), ZERO) or ZERO, decimals)
    if return_fee < ZERO:
        return 400, {"ok": False, "error": "INVALID_RETURN_FEE"}
    returned_at = normalize_iso(payload.get("returned_at")) or wd["requested_at"]
    recorded_at = normalize_iso(payload.get("recorded_at")) or returned_at

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED', returned_at = ? WHERE withdrawal_id = ?",
        (returned_at, withdrawal_id),
    )
    conn.execute(
        "INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at) VALUES (?, ?, ?, ?, ?, ?)",
        (return_id, withdrawal_id, fmt_money(return_fee, decimals), reason, returned_at, recorded_at),
    )

    if return_fee > ZERO:
        entity_id = wd["entity_id"]
        node = get_org_node(conn, entity_id)
        country = node["country"] if node else None
        target_period = resolve_open_period(conn, country, period_of(returned_at), period_of(recorded_at))
        z = quantize_money(ZERO, decimals)
        neg_fee = quantize_money(-return_fee, decimals)

        # Assign fee to merchant/agent/rider column matching entity type
        m_id = a_id = r_id = None
        m_d = a_d = r_d = z
        if node and node["node_type"] == "AGENT":
            a_id, a_d = entity_id, neg_fee
        elif conn.execute("SELECT 1 FROM rider_events WHERE rider_id = ? LIMIT 1", (entity_id,)).fetchone():
            r_id, r_d = entity_id, neg_fee
        else:
            m_id, m_d = entity_id, neg_fee

        append_ledger_entry(
            conn,
            order_id=None,
            entry_type="BANK_RETURN_FEE",
            period=target_period,
            currency=ccy,
            currency_decimals=decimals,
            merchant_id=m_id,
            agent_id=a_id,
            rider_id=r_id,
            merchant_delta=m_d,
            platform_delta=z,
            agent_delta=a_d,
            rider_delta=r_d,
            tax_delta=z,
            customer_cash_delta=neg_fee,
            occurred_at=returned_at,
            recorded_at=recorded_at,
            explanation=f"Bank return fee {return_id} for {withdrawal_id}: {reason}",
            country=country,
        )

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_money(return_fee, decimals),
    }
