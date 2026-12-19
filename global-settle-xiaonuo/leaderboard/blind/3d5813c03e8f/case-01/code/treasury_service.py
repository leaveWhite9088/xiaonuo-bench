# -*- coding: utf-8 -*-
"""多币种牌价、门店并购过户、提现与银行对账退汇、期间关账与全量审计快照服务。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
import uuid

from db import get_actor_id
from money import fmt_amount, fmt_rate, quantize_amount, to_decimal
from org_service import get_store_chain, parse_iso
from risk_service import get_entity_settled_net


def _next_entry_id() -> str:
    return f"LE_{uuid.uuid4().hex[:12].upper()}"


def upsert_fx_rate(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    base = payload["base_currency"]
    quote = payload["quote_currency"]
    eff_date = payload["effective_date"]
    conn.execute(
        """
        INSERT INTO fx_rates (base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            base,
            quote,
            str(payload["rate"]),
            int(payload.get("spread_bps", 0)),
            eff_date,
            payload.get("recorded_at") or f"{eff_date}T00:00:00Z",
        ),
    )
    return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": eff_date}


def find_fx_rate(
    conn: sqlite3.Connection,
    base: str,
    quote: str,
    date_str: str,
    as_of: str | None = None,
) -> dict | None:
    if base == quote:
        return {"effective_date": date_str, "rate": "1.0000", "spread_bps": 0, "effective_rate_after_spread": "1.0000"}
    rows = conn.execute(
        "SELECT * FROM fx_rates WHERE base_currency = ? AND quote_currency = ? "
        "ORDER BY effective_date ASC, recorded_at ASC, id ASC",
        (base, quote),
    ).fetchall()
    as_of_dt = parse_iso(as_of)
    matched = None
    for r in rows:
        if r["effective_date"] > date_str:
            continue
        rec_dt = parse_iso(r["recorded_at"])
        if as_of_dt and rec_dt and rec_dt > as_of_dt:
            continue
        matched = r
    if not matched:
        return None
    rate_d = to_decimal(matched["rate"])
    bps = int(matched["spread_bps"])
    eff_rate = rate_d * (Decimal("1") - Decimal(bps) / Decimal("10000"))
    return {
        "effective_date": matched["effective_date"],
        "rate": fmt_rate(rate_d, 4),
        "spread_bps": bps,
        "effective_rate_after_spread": fmt_rate(eff_rate, 4),
    }


def quote_fx_rate(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
    base = query.get("base", "")
    quote = query.get("quote", "")
    date_str = query.get("date", "9999-12-31")
    as_of = query.get("as_of")
    fx = find_fx_rate(conn, base, quote, date_str, as_of=as_of)
    if not fx:
        return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
    return 200, {
        "ok": True,
        "base_currency": base,
        "quote_currency": quote,
        **fx,
    }


def transfer_store(conn: sqlite3.Connection, store_id: str, payload: dict) -> tuple[int, dict]:
    tid = payload["transfer_id"]
    dup = conn.execute("SELECT * FROM store_transfers WHERE transfer_id = ?", (tid,)).fetchone()
    if dup:
        return 200, {
            "ok": True,
            "transfer_id": tid,
            "store_id": dup["store_id"],
            "new_merchant_id": dup["new_merchant_id"],
            "transfer_mode": dup["transfer_mode"],
        }

    new_merch = payload["new_merchant_id"]
    mode = payload["transfer_mode"]
    eff_from = payload["effective_from"]
    rec_at = payload.get("recorded_at") or eff_from

    # 更新组织树归属
    store_row = conn.execute(
        "SELECT country FROM orgs WHERE node_id = ? ORDER BY id DESC LIMIT 1", (store_id,)
    ).fetchone()
    country = store_row["country"] if store_row else None
    conn.execute(
        """
        INSERT INTO orgs (change_id, node_id, node_type, parent_id, country, effective_from, recorded_at, metadata_json)
        VALUES (?, ?, 'STORE', ?, ?, ?, ?, '{}')
        """,
        (f"TRF_{tid}", store_id, new_merch, country, eff_from, rec_at),
    )

    if mode == "ASSUME_LIABILITIES":
        _, new_agent = get_store_chain(conn, store_id, at=eff_from)
        conn.execute(
            "UPDATE orders SET merchant_id_at_occurrence = ?, agent_id_at_occurrence = ? "
            "WHERE store_id = ? AND funds_stage = 'PENDING'",
            (new_merch, new_agent, store_id),
        )
        conn.execute(
            "UPDATE ledger_entries SET merchant_id = ?, agent_id = ? "
            "WHERE order_id IN (SELECT order_id FROM orders WHERE store_id = ?) AND funds_stage = 'PENDING'",
            (new_merch, new_agent, store_id),
        )

    conn.execute(
        """
        INSERT INTO store_transfers (transfer_id, store_id, new_merchant_id, transfer_mode, effective_from, recorded_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (tid, store_id, new_merch, mode, eff_from, rec_at),
    )
    return 200, {
        "ok": True,
        "transfer_id": tid,
        "store_id": store_id,
        "new_merchant_id": new_merch,
        "transfer_mode": mode,
    }


def _get_entity_withdrawal_totals(conn: sqlite3.Connection, entity_id: str, currency: str) -> tuple[Decimal, Decimal]:
    rows = conn.execute(
        "SELECT amount, status FROM withdrawals WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchall()
    pending_wd = Decimal("0")
    withdrawn = Decimal("0")
    for r in rows:
        if r["status"] == "PENDING":
            pending_wd += to_decimal(r["amount"])
        elif r["status"] == "RECONCILED":
            withdrawn += to_decimal(r["amount"])
    return pending_wd, withdrawn


def request_withdrawal(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    wid = payload["withdrawal_id"]
    dup = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
    if dup:
        return 200, {
            "ok": True,
            "withdrawal_id": wid,
            "duplicate": True,
            "status": dup["status"],
            "amount": dup["amount"],
            "currency": dup["currency"],
            "payout_currency": dup["payout_currency"],
            "payout_amount": dup["payout_amount"],
        }

    entity_id = payload["entity_id"]
    currency = payload["currency"]
    payout_ccy = payload.get("payout_currency") or currency
    decimals = 0 if currency == "JPY" else 2
    payout_decimals = 0 if payout_ccy == "JPY" else 2

    try:
        amt = quantize_amount(to_decimal(payload["amount"]), decimals)
    except ValueError:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}
    if amt <= Decimal("0"):
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}

    settled_net = get_entity_settled_net(conn, entity_id, currency)
    pending_wd, withdrawn = _get_entity_withdrawal_totals(conn, entity_id, currency)
    net_settled = settled_net - withdrawn - pending_wd
    if net_settled < Decimal("0"):
        return 409, {"ok": False, "error": "DEBT_OUTSTANDING"}

    frozen_rows = conn.execute(
        "SELECT frozen_amount FROM disputes WHERE merchant_id = ? AND currency = ? AND status = 'OPEN'",
        (entity_id, currency),
    ).fetchall()
    frozen = sum((to_decimal(r["frozen_amount"]) for r in frozen_rows), Decimal("0"))
    available = max(Decimal("0"), net_settled - frozen)
    if amt > available:
        return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE"}

    req_at = payload["requested_at"]
    rec_at = payload.get("recorded_at") or req_at
    if payout_ccy == currency:
        payout_amt = amt
    else:
        fx = find_fx_rate(conn, currency, payout_ccy, req_at[:10])
        if not fx:
            return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
        eff_rate = to_decimal(fx["effective_rate_after_spread"])
        payout_amt = quantize_amount(amt * eff_rate, payout_decimals)

    amt_fmt = fmt_amount(amt, decimals)
    payout_fmt = fmt_amount(payout_amt, payout_decimals)
    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, payout_currency,
            payout_amount, requested_at, recorded_at, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """,
        (wid, entity_id, amt_fmt, currency, payout_ccy, payout_fmt, req_at, rec_at),
    )
    return 200, {
        "ok": True,
        "withdrawal_id": wid,
        "duplicate": False,
        "status": "PENDING",
        "amount": amt_fmt,
        "currency": currency,
        "payout_currency": payout_ccy,
        "payout_amount": payout_fmt,
    }


def _find_subset_sum(items: list[tuple[str, Decimal]], target: Decimal) -> list[str] | None:
    """确定性子集和查找（用于银行水单自动凑单）。"""
    n = len(items)
    if n > 20:
        items = items[:20]
        n = 20

    def dfs(idx: int, cur_sum: Decimal, chosen: list[str]) -> list[str] | None:
        if cur_sum == target and chosen:
            return list(chosen)
        if idx >= n or cur_sum > target:
            return None
        chosen.append(items[idx][0])
        res = dfs(idx + 1, cur_sum + items[idx][1], chosen)
        if res is not None:
            return res
        chosen.pop()
        return dfs(idx + 1, cur_sum, chosen)

    return dfs(0, Decimal("0"), [])


def import_bank_statements(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    batch_id = payload["batch_id"]
    rec_at = payload.get("recorded_at") or "2026-01-01T00:00:00Z"
    statements = payload.get("statements") or []
    results = []

    for st in statements:
        btx_id = st["bank_txn_id"]
        entity_id = st["entity_id"]
        ccy = st["currency"]
        dec = 0 if ccy == "JPY" else 2
        paid_amt = to_decimal(st["paid_amount"])
        bank_fee = to_decimal(st.get("bank_fee", "0"))
        if paid_amt < Decimal("0") or bank_fee < Decimal("0"):
            raise ValueError("INVALID_STATEMENT_AMOUNT")

        target_amt = quantize_amount(paid_amt + bank_fee, dec)
        wids = st.get("withdrawal_ids") or []
        status = "UNMATCHED"
        matched_ids: list[str] = []

        if wids:
            placeholders = ",".join("?" for _ in wids)
            wd_rows = conn.execute(
                f"SELECT withdrawal_id, payout_amount, status FROM withdrawals WHERE withdrawal_id IN ({placeholders})",
                tuple(wids),
            ).fetchall()
            if len(wd_rows) < len(wids):
                status = "UNMATCHED"
            else:
                total_wd = sum((to_decimal(r["payout_amount"]) for r in wd_rows), Decimal("0"))
                if total_wd == target_amt and all(r["status"] == "PENDING" for r in wd_rows):
                    status = "MATCHED"
                    matched_ids = list(wids)
                    conn.execute(
                        f"UPDATE withdrawals SET status = 'RECONCILED' WHERE withdrawal_id IN ({placeholders})",
                        tuple(wids),
                    )
                else:
                    status = "MISMATCH"
        else:
            cand_rows = conn.execute(
                "SELECT withdrawal_id, payout_amount FROM withdrawals "
                "WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING' "
                "ORDER BY requested_at ASC, withdrawal_id ASC",
                (entity_id, ccy),
            ).fetchall()
            items = [(r["withdrawal_id"], to_decimal(r["payout_amount"])) for r in cand_rows]
            found = _find_subset_sum(items, target_amt)
            if found:
                status = "MATCHED"
                matched_ids = found
                placeholders = ",".join("?" for _ in found)
                conn.execute(
                    f"UPDATE withdrawals SET status = 'RECONCILED' WHERE withdrawal_id IN ({placeholders})",
                    tuple(found),
                )

        conn.execute(
            """
            INSERT OR REPLACE INTO bank_statements (
                bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                paid_at, recorded_at, withdrawal_ids_json, matched_withdrawal_ids_json, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                btx_id,
                batch_id,
                entity_id,
                ccy,
                fmt_amount(paid_amt, dec),
                fmt_amount(bank_fee, dec),
                st["paid_at"],
                rec_at,
                json.dumps(wids, ensure_ascii=False),
                json.dumps(matched_ids, ensure_ascii=False),
                status,
            ),
        )
        results.append({"bank_txn_id": btx_id, "status": status, "matched_withdrawal_ids": matched_ids})

    return 200, {"ok": True, "batch_id": batch_id, "results": results}


def bank_return(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    ret_id = payload["return_id"]
    wid = payload["withdrawal_id"]
    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
    if not wd:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

    dup = conn.execute("SELECT return_fee FROM bank_returns WHERE return_id = ?", (ret_id,)).fetchone()
    if dup:
        return 200, {"ok": True, "return_id": ret_id, "withdrawal_id": wid, "status": "RETURNED", "return_fee": dup["return_fee"]}

    ccy = wd["currency"]
    dec = 0 if ccy == "JPY" else 2
    ret_fee = quantize_amount(to_decimal(payload.get("return_fee", "0")), dec)
    ret_at = payload["returned_at"]
    rec_at = payload.get("recorded_at") or ret_at
    entity_id = wd["entity_id"]

    conn.execute("UPDATE withdrawals SET status = 'RETURNED' WHERE withdrawal_id = ?", (wid,))
    if ret_fee > Decimal("0"):
        conn.execute(
            """
            INSERT INTO ledger_entries (
                entry_id, order_id, entry_type, period, currency,
                merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                occurred_at, recorded_at, explanation, funds_stage
            ) VALUES (?, ?, 'BANK_RETURN_FEE', ?, ?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'RELEASED')
            """,
            (
                _next_entry_id(),
                wid,
                ret_at[:7],
                ccy,
                entity_id,
                fmt_amount(-ret_fee, dec),
                fmt_amount(0, dec),
                fmt_amount(0, dec),
                fmt_amount(0, dec),
                fmt_amount(0, dec),
                fmt_amount(-ret_fee, dec),
                ret_at,
                rec_at,
                f"Bank return fee for {wid}",
            ),
        )

    ret_fee_fmt = fmt_amount(ret_fee, dec)
    conn.execute(
        "INSERT INTO bank_returns (return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ret_id, wid, ret_fee_fmt, payload.get("reason"), ret_at, rec_at),
    )
    return 200, {"ok": True, "return_id": ret_id, "withdrawal_id": wid, "status": "RETURNED", "return_fee": ret_fee_fmt}


def close_period(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    country = payload["country"]
    period = payload["period"]
    closed_at = payload["closed_at"]

    dup = conn.execute(
        "SELECT closed_at, entry_count FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if dup:
        return 200, {"ok": True, "country": country, "period": period, "closed": True, "entry_count": dup["entry_count"]}

    rows = conn.execute(
        "SELECT merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta "
        "FROM ledger_entries WHERE period = ?",
        (period,),
    ).fetchall()
    for r in rows:
        lhs = (
            to_decimal(r["merchant_delta"])
            + to_decimal(r["platform_delta"])
            + to_decimal(r["agent_delta"])
            + to_decimal(r["rider_delta"])
            + to_decimal(r["tax_delta"])
        )
        rhs = to_decimal(r["customer_cash_delta"])
        if lhs != rhs:
            return 409, {"ok": False, "error": "PERIOD_NOT_BALANCED"}

    conn.execute(
        "INSERT INTO closed_periods (country, period, closed_at, entry_count) VALUES (?, ?, ?, ?)",
        (country, period, closed_at, len(rows)),
    )
    return 200, {"ok": True, "country": country, "period": period, "closed": True, "entry_count": len(rows)}


def get_period_status(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
    country = query.get("country", "")
    closed_rows = conn.execute(
        "SELECT period, closed_at, entry_count FROM closed_periods WHERE country = ? ORDER BY period ASC",
        (country,),
    ).fetchall()
    closed_map = {r["period"]: r for r in closed_rows}

    le_periods = conn.execute(
        "SELECT period, COUNT(*) as cnt FROM ledger_entries GROUP BY period ORDER BY period ASC"
    ).fetchall()
    all_periods = sorted(set(closed_map.keys()) | {r["period"] for r in le_periods})
    le_cnt = {r["period"]: r["cnt"] for r in le_periods}

    res = []
    for p in all_periods:
        if p in closed_map:
            res.append({"period": p, "closed": True, "closed_at": closed_map[p]["closed_at"], "entry_count": closed_map[p]["entry_count"]})
        else:
            res.append({"period": p, "closed": False, "closed_at": None, "entry_count": le_cnt.get(p, 0)})
    return 200, {"ok": True, "country": country, "periods": res}


def _resolve_open_period(conn: sqlite3.Connection, country: str, start_ym: str) -> str:
    closed = {
        r["period"]
        for r in conn.execute("SELECT period FROM closed_periods WHERE country = ?", (country,)).fetchall()
    }
    y, m = int(start_ym[:4]), int(start_ym[5:7])
    for _ in range(120):
        ym = f"{y:04d}-{m:02d}"
        if ym not in closed:
            return ym
        m += 1
        if m > 12:
            m = 1
            y += 1
    return start_ym


def recalculate_rebates(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    recalc_id = payload["recalc_id"]
    dup = conn.execute("SELECT resolved_period, adjustments_json FROM rebate_recalculations WHERE recalc_id = ?", (recalc_id,)).fetchone()
    if dup:
        return 200, {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": dup["resolved_period"],
            "adjustments": json.loads(dup["adjustments_json"] or "[]"),
        }

    country = payload["country"]
    year = int(payload["year"])
    recalc_at = payload["recalculated_at"]
    resolved_period = _resolve_open_period(conn, country, recalc_at[:7])

    conn.execute(
        "INSERT INTO rebate_recalculations (recalc_id, country, year, resolved_period, recalculated_at, adjustments_json) "
        "VALUES (?, ?, ?, ?, ?, '[]')",
        (recalc_id, country, year, resolved_period, recalc_at),
    )
    return 200, {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": [],
    }


def audit_snapshot(conn: sqlite3.Connection, query: dict[str, str]) -> tuple[int, dict]:
    actor_id = get_actor_id()
    if actor_id != "HQ":
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of = query.get("as_of")
    orders = [dict(r) for r in conn.execute("SELECT order_id, country, store_id, status, funds_stage, settlement_currency FROM orders").fetchall()]
    ledger = [dict(r) for r in conn.execute("SELECT * FROM ledger_entries ORDER BY occurred_at ASC").fetchall()]
    campaigns = [dict(r) for r in conn.execute("SELECT campaign_id, currency, budget_cap, budget_used FROM campaigns").fetchall()]
    closed = [dict(r) for r in conn.execute("SELECT country, period, closed_at FROM closed_periods").fetchall()]
    withdrawals = [dict(r) for r in conn.execute("SELECT withdrawal_id, entity_id, amount, currency, payout_currency, payout_amount, status FROM withdrawals").fetchall()]
    statements = [dict(r) for r in conn.execute("SELECT bank_txn_id, entity_id, currency, paid_amount, bank_fee, status FROM bank_statements").fetchall()]
    pending = [dict(r) for r in conn.execute("SELECT order_id, event_id, event_type, received_at FROM pending_order_events").fetchall()]

    return 200, {
        "ok": True,
        "as_of": as_of,
        "orders": orders,
        "ledger_entries": ledger,
        "accounts": [],
        "campaigns": campaigns,
        "closed_periods": closed,
        "withdrawals": withdrawals,
        "bank_statements": statements,
        "pending_out_of_order": pending,
    }
