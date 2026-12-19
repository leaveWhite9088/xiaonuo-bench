# -*- coding: utf-8 -*-
"""Round 3 全球资金司库服务：牌价与点差、提现、银行回单自动凑单与乱序补偿、退汇、封账寻址与全量审计快照。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from db import check_stage_fault
from decimal_utils import ZERO, ValidationError, fmt_fx, fmt_money, iso_key, parse_decimal, period_of, quantize_money
from ledger_service import append_ledger_entry, compute_entity_balances_in_tx
from org_service import _load_org_snapshot, get_ancestor_chain, get_rider_info
from rule_service import get_currency_decimals


def _next_month(period: str) -> str:
    y, m = int(period[:4]), int(period[5:7])
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


def resolve_open_period(
    conn: sqlite3.Connection,
    country: str,
    natural_period: str,
    recorded_period: str,
) -> str:
    """若自然归属月未关账则返回自然归属月；否则从 max(自然归属月, 记录月) 起顺延至首个未关账月。"""
    cc = (country or "").upper()
    row = conn.execute(
        "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
        (cc, natural_period),
    ).fetchone()
    if not row:
        return natural_period
    cand = max(natural_period, recorded_period)
    for _ in range(120):
        c_row = conn.execute(
            "SELECT 1 FROM closed_periods WHERE country = ? AND period = ?",
            (cc, cand),
        ).fetchone()
        if not c_row:
            return cand
        cand = _next_month(cand)
    return cand


def _resolve_entity_meta(conn: sqlite3.Connection, entity_id: str, as_of_key: str | None = None) -> tuple[str, str, str]:
    """解析实体 (entity_type, country, parent_agent_id)。"""
    snapshot = _load_org_snapshot(conn, effective_at_key=as_of_key, as_of_key=as_of_key)
    if entity_id in snapshot:
        info = snapshot[entity_id]
        ntype = info["node_type"]
        country = info.get("country") or ""
        agent_id = entity_id if ntype == "AGENT" else "HQ"
        for anc in get_ancestor_chain(entity_id, snapshot):
            if snapshot.get(anc, {}).get("node_type") == "AGENT":
                agent_id = anc
                break
        if not country:
            for anc in get_ancestor_chain(entity_id, snapshot):
                if snapshot.get(anc, {}).get("country"):
                    country = snapshot[anc]["country"]
                    break
        return ntype, country, agent_id
    rider = get_rider_info(conn, entity_id, effective_at_key=as_of_key, as_of_key=as_of_key)
    if rider["agent_id"] or rider["country"]:
        return "RIDER", rider["country"] or "", rider["agent_id"] or "HQ"
    return "MERCHANT", "", "HQ"


# -------------------- #29–#30 汇率牌价与换汇点差 --------------------
def find_fx_rate(
    conn: sqlite3.Connection,
    base_currency: str,
    quote_currency: str,
    date_str: str,
    *,
    as_of_key: str | None = None,
) -> dict[str, Any] | None:
    base = base_currency.upper()
    quote = quote_currency.upper()
    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": date_str,
            "rate": Decimal("1"),
            "spread_bps": 0,
            "effective_rate_after_spread": Decimal("1"),
        }
    clauses = ["base_currency = ?", "quote_currency = ?", "effective_date <= ?"]
    params: list[Any] = [base, quote, date_str[:10]]
    if as_of_key is not None:
        clauses.append("recorded_at_key <= ?")
        params.append(as_of_key)
    row = conn.execute(
        f"""
        SELECT *
        FROM fx_rates
        WHERE {' AND '.join(clauses)}
        ORDER BY effective_date DESC, recorded_at_key DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if not row:
        return None
    rate = Decimal(row["rate"])
    spread_bps = int(row["spread_bps"])
    eff_rate = rate * (Decimal("1") - Decimal(spread_bps) / Decimal("10000"))
    return {
        "base_currency": base,
        "quote_currency": quote,
        "effective_date": row["effective_date"],
        "rate": rate,
        "spread_bps": spread_bps,
        "effective_rate_after_spread": eff_rate,
    }


def upsert_fx_rate(db_manager, payload: dict) -> tuple[int, dict]:
    base = str(payload.get("base_currency") or "").strip().upper()
    quote = str(payload.get("quote_currency") or "").strip().upper()
    eff_date = str(payload.get("effective_date") or "").strip()[:10]
    recorded_at = payload.get("recorded_at") or f"{eff_date}T00:00:00Z"

    if not base or not quote or len(eff_date) != 10:
        return 400, {"ok": False, "error": "INVALID_FX_PAYLOAD"}
    try:
        rate = parse_decimal(payload.get("rate"), "rate", allow_negative=False)
        if rate <= ZERO:
            return 400, {"ok": False, "error": "FX_RATE_MUST_BE_POSITIVE"}
        spread_bps = int(payload.get("spread_bps", 0))
        if spread_bps < 0 or spread_bps >= 10000:
            return 400, {"ok": False, "error": "INVALID_SPREAD_BPS"}
        rec_key = iso_key(recorded_at, "recorded_at")
    except (ValidationError, ValueError, TypeError) as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        conn.execute(
            """
            INSERT INTO fx_rates(base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at, recorded_at_key)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (base, quote, format(rate, "f"), spread_bps, eff_date, str(recorded_at), rec_key),
        )
    return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": eff_date}


def get_fx_quote(db_manager, query: dict[str, str]) -> tuple[int, dict]:
    base = str(query.get("base") or "").strip().upper()
    quote = str(query.get("quote") or "").strip().upper()
    date_str = str(query.get("date") or "").strip()[:10]
    as_of_raw = query.get("as_of")
    if not base or not quote or len(date_str) != 10:
        return 400, {"ok": False, "error": "MISSING_FX_QUERY_PARAMS"}
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        fx = find_fx_rate(conn, base, quote, date_str, as_of_key=as_of_key)
    if not fx:
        return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
    return 200, {
        "ok": True,
        "base_currency": fx["base_currency"],
        "quote_currency": fx["quote_currency"],
        "effective_date": fx["effective_date"],
        "rate": fmt_fx(fx["rate"]),
        "spread_bps": fx["spread_bps"],
        "effective_rate_after_spread": fmt_fx(fx["effective_rate_after_spread"]),
    }


# -------------------- 子集自动凑单匹配算法 --------------------
def _to_minor_units(amt: Decimal, decimals: int) -> int:
    scale = Decimal(10) ** decimals
    return int((amt * scale).to_integral_value())


def _find_subset_match(items: list[tuple[str, int]], target: int) -> list[str] | None:
    """确定性子集和搜索（按申请时间升序优先选择更早提现单）。"""
    if target <= 0 or not items:
        return None
    # 快速检查单笔直接命中
    for wid, val in items:
        if val == target:
            return [wid]

    n = len(items)
    # 后缀和剪枝 + 失败状态记忆化
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + items[i][1]
    if suffix[0] < target:
        return None

    dead: set[tuple[int, int]] = set()
    chosen: list[str] = []
    steps = [0]
    max_steps = 50000

    def dfs(idx: int, rem: int) -> bool:
        if rem == 0:
            return True
        if idx >= n or rem < 0 or suffix[idx] < rem:
            return False
        if (idx, rem) in dead:
            return False
        steps[0] += 1
        if steps[0] > max_steps:
            return False
        wid, val = items[idx]
        if val <= rem:
            chosen.append(wid)
            if dfs(idx + 1, rem - val):
                return True
            chosen.pop()
        if dfs(idx + 1, rem):
            return True
        dead.add((idx, rem))
        return False

    return list(chosen) if dfs(0, target) else None


def _try_match_statement_in_tx(
    conn: sqlite3.Connection,
    *,
    entity_id: str,
    payout_currency: str,
    paid_amount: Decimal,
    bank_fee: Decimal,
    req_wids: list[str] | None,
    rec_key: str,
) -> tuple[str, list[str]]:
    """尝试将单条银行回单与 PENDING 提现单核销匹配。"""
    decimals = get_currency_decimals(conn, payout_currency)
    target = quantize_money(paid_amount + bank_fee, decimals)

    if req_wids:
        rows: list[sqlite3.Row] = []
        for wid in req_wids:
            r = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if r is None:
                # 指定提现单尚未到达：暂存 UNMATCHED 等待乱序补偿
                return "UNMATCHED", []
            rows.append(r)

        if any(r["status"] != "PENDING" or r["entity_id"] != entity_id or r["payout_currency"] != payout_currency for r in rows):
            return "MISMATCH", []

        total_payout = sum((Decimal(r["payout_amount"]) for r in rows), ZERO)
        if quantize_money(total_payout, decimals) == target:
            for r in rows:
                conn.execute(
                    "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at_key = ? WHERE withdrawal_id = ?",
                    (rec_key, r["withdrawal_id"]),
                )
            return "MATCHED", [r["withdrawal_id"] for r in rows]
        return "MISMATCH", []

    # 未指定 withdrawal_ids：按申请时间确定性自动凑单
    pending_rows = conn.execute(
        """
        SELECT withdrawal_id, payout_amount
        FROM withdrawals
        WHERE entity_id = ?
          AND payout_currency = ?
          AND status = 'PENDING'
        ORDER BY requested_at_key ASC, withdrawal_id ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()
    items = [(r["withdrawal_id"], _to_minor_units(Decimal(r["payout_amount"]), decimals)) for r in pending_rows]
    target_int = _to_minor_units(target, decimals)
    matched = _find_subset_match(items, target_int)
    if matched:
        for wid in matched:
            conn.execute(
                "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at_key = ? WHERE withdrawal_id = ?",
                (rec_key, wid),
            )
        return "MATCHED", matched
    return "UNMATCHED", []


def _retry_unmatched_statements_for(
    conn: sqlite3.Connection,
    entity_id: str,
    payout_currency: str,
    rec_key: str,
) -> None:
    """当新提现单到达时，自动补偿重跑此前暂存的 UNMATCHED 银行回单。"""
    unmatched = conn.execute(
        """
        SELECT *
        FROM bank_statements
        WHERE status = 'UNMATCHED'
          AND entity_id = ?
          AND currency = ?
        ORDER BY paid_at_key ASC, id ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()
    for stmt in unmatched:
        req_wids = json.loads(stmt["requested_withdrawal_ids_json"]) if stmt["requested_withdrawal_ids_json"] else None
        status, matched = _try_match_statement_in_tx(
            conn,
            entity_id=entity_id,
            payout_currency=payout_currency,
            paid_amount=Decimal(stmt["paid_amount"]),
            bank_fee=Decimal(stmt["bank_fee"]),
            req_wids=req_wids,
            rec_key=rec_key,
        )
        if status != "UNMATCHED":
            conn.execute(
                "UPDATE bank_statements SET status = ?, matched_withdrawal_ids_json = ? WHERE id = ?",
                (status, json.dumps(matched, ensure_ascii=False), stmt["id"]),
            )


# -------------------- #32 发起提现申请 --------------------
def request_withdrawal(db_manager, payload: dict) -> tuple[int, dict]:
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
    requested_at = payload.get("requested_at")
    recorded_at = payload.get("recorded_at") or requested_at

    if not withdrawal_id or not entity_id or not currency:
        return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}
    try:
        amount = parse_decimal(payload.get("amount"), "amount", allow_negative=False)
        if amount <= ZERO:
            return 400, {"ok": False, "error": "WITHDRAWAL_AMOUNT_MUST_BE_POSITIVE"}
        req_key = iso_key(requested_at, "requested_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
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

        src_dec = get_currency_decimals(conn, currency)
        dst_dec = get_currency_decimals(conn, payout_currency)
        amt_q = quantize_money(amount, src_dec)

        bal = compute_entity_balances_in_tx(conn, entity_id, currency)
        if bal["debt_balance"] > ZERO:
            return 409, {"ok": False, "error": "OUTSTANDING_DEBT", "debt_balance": fmt_money(bal["debt_balance"], src_dec)}
        if amt_q > bal["available_balance"]:
            return 409, {
                "ok": False,
                "error": "INSUFFICIENT_AVAILABLE_BALANCE",
                "available_balance": fmt_money(bal["available_balance"], src_dec),
            }

        if payout_currency == currency:
            eff_rate = Decimal("1")
            payout_amt = quantize_money(amt_q, dst_dec)
        else:
            fx = find_fx_rate(conn, currency, payout_currency, str(requested_at)[:10], as_of_key=rec_key)
            if not fx:
                return 404, {"ok": False, "error": f"FX_RATE_NOT_FOUND: {currency}->{payout_currency}"}
            eff_rate = fx["effective_rate_after_spread"]
            payout_amt = quantize_money(amt_q * eff_rate, dst_dec)

        etype, country, _ = _resolve_entity_meta(conn, entity_id, as_of_key=rec_key)
        if not country:
            r_cc = conn.execute(
                "SELECT country FROM orders WHERE (merchant_id = ? OR agent_id = ? OR rider_id = ?) LIMIT 1",
                (entity_id, entity_id, entity_id),
            ).fetchone()
            country = r_cc["country"] if r_cc else ""

        amt_str = fmt_money(amt_q, src_dec)
        payout_str = fmt_money(payout_amt, dst_dec)

        conn.execute(
            """
            INSERT INTO withdrawals(
                withdrawal_id, entity_id, entity_type, country, currency, amount,
                payout_currency, payout_amount, fx_rate_used, status,
                requested_at, requested_at_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
            """,
            (
                withdrawal_id,
                entity_id,
                etype,
                country,
                currency,
                amt_str,
                payout_currency,
                payout_str,
                fmt_fx(eff_rate),
                str(requested_at),
                req_key,
                str(recorded_at),
                rec_key,
            ),
        )

        check_stage_fault("FAIL_MID_WITHDRAWAL")

        # 触发乱序先到的银行回单自动补偿核销
        _retry_unmatched_statements_for(conn, entity_id, payout_currency, rec_key)
        latest = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
        final_status = latest["status"] if latest else "PENDING"

    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": final_status,
        "amount": amt_str,
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": payout_str,
    }


# -------------------- #33 批量导入银行回单核销对账 --------------------
def reconcile_bank_statements(db_manager, payload: dict) -> tuple[int, dict]:
    batch_id = str(payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    recorded_at = payload.get("recorded_at")
    statements = payload.get("statements")

    if not batch_id or not isinstance(statements, list):
        return 400, {"ok": False, "error": "INVALID_BATCH_PAYLOAD"}
    try:
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    try:
        with db_manager.transaction(immediate=True) as conn:
            existing_batch = conn.execute(
                "SELECT response_json FROM bank_statement_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
            if existing_batch:
                return 200, {**json.loads(existing_batch["response_json"]), "duplicate": True}

            results: list[dict[str, Any]] = []
            for idx, st in enumerate(statements):
                if not isinstance(st, dict):
                    if atomic:
                        raise ValidationError(f"statements[{idx}] must be an object")
                    results.append({"bank_txn_id": None, "status": "INVALID", "matched_withdrawal_ids": []})
                    continue

                txn_id = str(st.get("bank_txn_id") or "").strip()
                entity_id = str(st.get("entity_id") or "").strip()
                ccy = str(st.get("currency") or "").strip().upper()
                paid_at = st.get("paid_at") or recorded_at
                raw_wids = st.get("withdrawal_ids")

                try:
                    if not txn_id or not entity_id or not ccy:
                        raise ValidationError(f"statements[{idx}] missing required fields")
                    paid_amt = parse_decimal(st.get("paid_amount"), f"statements[{idx}].paid_amount", allow_negative=False)
                    bank_fee = parse_decimal(st.get("bank_fee", "0"), f"statements[{idx}].bank_fee", allow_negative=False)
                    paid_key = iso_key(paid_at, f"statements[{idx}].paid_at")
                except ValidationError as exc:
                    if atomic:
                        raise
                    results.append({"bank_txn_id": txn_id, "status": "INVALID", "error": str(exc), "matched_withdrawal_ids": []})
                    continue

                dup_stmt = conn.execute(
                    "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
                    (txn_id,),
                ).fetchone()
                if dup_stmt:
                    results.append(
                        {
                            "bank_txn_id": txn_id,
                            "status": dup_stmt["status"],
                            "matched_withdrawal_ids": json.loads(dup_stmt["matched_withdrawal_ids_json"] or "[]"),
                            "duplicate": True,
                        }
                    )
                    continue

                decimals = get_currency_decimals(conn, ccy)
                paid_q = quantize_money(paid_amt, decimals)
                fee_q = quantize_money(bank_fee, decimals)
                req_wids = [str(w) for w in raw_wids] if (isinstance(raw_wids, list) and len(raw_wids) > 0) else None

                status, matched = _try_match_statement_in_tx(
                    conn,
                    entity_id=entity_id,
                    payout_currency=ccy,
                    paid_amount=paid_q,
                    bank_fee=fee_q,
                    req_wids=req_wids,
                    rec_key=rec_key,
                )

                conn.execute(
                    """
                    INSERT INTO bank_statements(
                        bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                        paid_at, paid_at_key, recorded_at, recorded_at_key,
                        requested_withdrawal_ids_json, matched_withdrawal_ids_json, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        txn_id,
                        batch_id,
                        entity_id,
                        ccy,
                        fmt_money(paid_q, decimals),
                        fmt_money(fee_q, decimals),
                        str(paid_at),
                        paid_key,
                        str(recorded_at),
                        rec_key,
                        json.dumps(req_wids, ensure_ascii=False) if req_wids is not None else None,
                        json.dumps(matched, ensure_ascii=False),
                        status,
                    ),
                )
                check_stage_fault("FAIL_MID_RECONCILE")
                results.append({"bank_txn_id": txn_id, "status": status, "matched_withdrawal_ids": matched})

            resp = {"ok": True, "batch_id": batch_id, "results": results}
            conn.execute(
                "INSERT INTO bank_statement_batches(batch_id, atomic, recorded_at, response_json) VALUES (?, ?, ?, ?)",
                (batch_id, 1 if atomic else 0, str(recorded_at), json.dumps(resp, ensure_ascii=False)),
            )
            return 200, resp
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}


# -------------------- #34 银行退汇冲正与退票费入账 --------------------
def bank_return(db_manager, payload: dict) -> tuple[int, dict]:
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    reason = str(payload.get("reason") or "")
    returned_at = payload.get("returned_at")
    recorded_at = payload.get("recorded_at") or returned_at

    if not return_id or not withdrawal_id:
        return 400, {"ok": False, "error": "INVALID_BANK_RETURN_PAYLOAD"}
    try:
        return_fee = parse_decimal(payload.get("return_fee", "0"), "return_fee", allow_negative=False)
        ret_key = iso_key(returned_at, "returned_at")
        rec_key = iso_key(recorded_at, "recorded_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "return_id": existing["return_id"],
                "withdrawal_id": existing["withdrawal_id"],
                "status": "RETURNED",
                "return_fee": existing["return_fee"],
            }

        wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
        if not wd:
            return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

        currency = wd["currency"]
        decimals = get_currency_decimals(conn, currency)
        fee_q = quantize_money(return_fee, decimals)
        fee_str = fmt_money(fee_q, decimals)
        z = quantize_money(ZERO, decimals)

        if wd["status"] == "RETURNED":
            return 200, {
                "ok": True,
                "duplicate": True,
                "return_id": return_id,
                "withdrawal_id": withdrawal_id,
                "status": "RETURNED",
                "return_fee": fee_str,
            }

        conn.execute(
            "UPDATE withdrawals SET status = 'RETURNED', returned_at_key = ? WHERE withdrawal_id = ?",
            (rec_key, withdrawal_id),
        )
        conn.execute(
            """
            INSERT INTO bank_returns(
                return_id, withdrawal_id, return_fee, reason,
                returned_at, returned_at_key, recorded_at, recorded_at_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (return_id, withdrawal_id, fee_str, reason, str(returned_at), ret_key, str(recorded_at), rec_key),
        )

        entity_id = wd["entity_id"]
        etype, country, parent_agent = _resolve_entity_meta(conn, entity_id, as_of_key=rec_key)
        country = wd["country"] or country
        if not country:
            rc = conn.execute("SELECT country FROM rules WHERE settlement_currency = ? LIMIT 1", (currency,)).fetchone()
            country = rc["country"] if rc else ""

        natural_p = period_of(returned_at)
        rec_p = period_of(recorded_at)
        resolved_p = resolve_open_period(conn, country, natural_p, rec_p)

        m_id, a_id, r_id = "", parent_agent, None
        m_d, a_d, r_d = z, z, z
        if wd["entity_type"] == "RIDER" or etype == "RIDER":
            r_id = entity_id
            r_d = -fee_q
        elif wd["entity_type"] == "AGENT" or etype == "AGENT":
            a_id = entity_id
            a_d = -fee_q
        else:
            m_id = entity_id
            m_d = -fee_q

        splits = {
            "customer_paid": fmt_money(-fee_q, decimals),
            "merchant_net": fmt_money(m_d, decimals),
            "platform_net": fmt_money(z, decimals),
            "agent_net": fmt_money(a_d, decimals),
            "rider_net": fmt_money(r_d, decimals),
            "tax_amount": fmt_money(z, decimals),
        }
        append_ledger_entry(
            conn,
            order_id=return_id,
            entry_type="BANK_RETURN_FEE",
            period=resolved_p,
            currency=currency,
            merchant_id=m_id,
            agent_id=a_id,
            rider_id=r_id,
            splits=splits,
            occurred_at=str(returned_at),
            occurred_at_key=ret_key,
            recorded_at=str(recorded_at),
            recorded_at_key=rec_key,
            explanation=f"Bank return fee for {withdrawal_id}: {reason}",
            affects_pending=False,
            origin_period=natural_p,
            country=country,
        )

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fee_str,
    }


# -------------------- #35–#36 会计期间守恒校验与封账 --------------------
def close_period(db_manager, payload: dict) -> tuple[int, dict]:
    country = str(payload.get("country") or "").strip().upper()
    period = str(payload.get("period") or "").strip()
    closed_at = payload.get("closed_at")

    if not country or len(period) != 7 or period[4] != "-":
        return 400, {"ok": False, "error": "INVALID_CLOSE_PERIOD_PAYLOAD"}
    try:
        closed_key = iso_key(closed_at, "closed_at")
    except ValidationError as exc:
        return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=True) as conn:
        existing = conn.execute(
            "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?",
            (country, period),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "duplicate": True,
                "country": country,
                "period": period,
                "closed": True,
                "entry_count": int(existing["entry_count"]),
            }

        rows = conn.execute(
            """
            SELECT l.entry_id, l.merchant_delta, l.platform_delta, l.agent_delta,
                   l.rider_delta, l.tax_delta, l.customer_cash_delta
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE COALESCE(l.country, o.country) = ?
              AND l.period = ?
            """,
            (country, period),
        ).fetchall()

        for r in rows:
            s5 = (
                Decimal(r["merchant_delta"])
                + Decimal(r["platform_delta"])
                + Decimal(r["agent_delta"])
                + Decimal(r["rider_delta"])
                + Decimal(r["tax_delta"])
            )
            if s5 != Decimal(r["customer_cash_delta"]):
                return 409, {
                    "ok": False,
                    "error": "PERIOD_NOT_BALANCED",
                    "entry_id": r["entry_id"],
                }

        entry_count = len(rows)
        conn.execute(
            "INSERT INTO closed_periods(country, period, closed_at, closed_at_key, entry_count) VALUES (?, ?, ?, ?, ?)",
            (country, period, str(closed_at), closed_key, entry_count),
        )

    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": entry_count,
    }


def get_periods_status(db_manager, query: dict[str, str]) -> tuple[int, dict]:
    country = str(query.get("country") or "").strip().upper()
    as_of_raw = query.get("as_of")
    if not country:
        return 400, {"ok": False, "error": "MISSING_COUNTRY"}
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        l_clauses = ["COALESCE(l.country, o.country) = ?"]
        l_params: list[Any] = [country]
        if as_of_key is not None:
            l_clauses.append("l.recorded_at_key <= ?")
            l_params.append(as_of_key)

        counts_rows = conn.execute(
            f"""
            SELECT l.period, COUNT(*) AS cnt
            FROM ledger_entries l
            LEFT JOIN orders o ON o.order_id = l.order_id
            WHERE {' AND '.join(l_clauses)}
            GROUP BY l.period
            """,
            l_params,
        ).fetchall()
        counts = {r["period"]: int(r["cnt"]) for r in counts_rows}

        c_clauses = ["country = ?"]
        c_params: list[Any] = [country]
        if as_of_key is not None:
            c_clauses.append("closed_at_key <= ?")
            c_params.append(as_of_key)
        closed_rows = conn.execute(
            f"SELECT period, closed_at, entry_count FROM closed_periods WHERE {' AND '.join(c_clauses)}",
            c_params,
        ).fetchall()
        closed_map = {r["period"]: (r["closed_at"], int(r["entry_count"])) for r in closed_rows}

        all_periods = sorted(set(counts.keys()) | set(closed_map.keys()))
        items = []
        for p in all_periods:
            if p in closed_map:
                items.append(
                    {
                        "period": p,
                        "closed": True,
                        "closed_at": closed_map[p][0],
                        "entry_count": counts.get(p, closed_map[p][1]),
                    }
                )
            else:
                items.append(
                    {
                        "period": p,
                        "closed": False,
                        "closed_at": None,
                        "entry_count": counts.get(p, 0),
                    }
                )

    return 200, {"ok": True, "country": country, "periods": items}


# -------------------- #38 总部全量双时间线审计快照 --------------------
def get_audit_snapshot(db_manager, actor_id: str, query: dict[str, str]) -> tuple[int, dict]:
    if actor_id != "HQ":
        return 403, {"ok": False, "error": "FORBIDDEN"}

    as_of_raw = query.get("as_of")
    as_of_key = None
    if as_of_raw:
        try:
            as_of_key = iso_key(as_of_raw, "as_of")
        except ValidationError as exc:
            return 400, {"ok": False, "error": str(exc)}

    with db_manager.transaction(immediate=False) as conn:
        # Orders
        o_sql = "SELECT * FROM orders"
        o_params: list[Any] = []
        if as_of_key is not None:
            o_sql += " WHERE create_recorded_at_key <= ?"
            o_params.append(as_of_key)
        o_sql += " ORDER BY order_id ASC"
        order_rows = conn.execute(o_sql, o_params).fetchall()

        released_set = {
            r["order_id"]
            for r in conn.execute(
                "SELECT order_id FROM settlement_release_items WHERE (? IS NULL OR recorded_at_key <= ?)",
                (as_of_key, as_of_key),
            ).fetchall()
        }
        orders_out = []
        order_country_map: dict[str, str] = {}
        for o in order_rows:
            order_country_map[o["order_id"]] = o["country"]
            if as_of_key is not None:
                if o["settled_recorded_at_key"] and o["settled_recorded_at_key"] <= as_of_key:
                    st = o["status"]
                    fs = "RELEASED" if o["order_id"] in released_set else "PENDING"
                else:
                    st = "CREATED"
                    fs = "UNSETTLED"
            else:
                st = o["status"]
                fs = o["funds_stage"]
            orders_out.append(
                {
                    "order_id": o["order_id"],
                    "country": o["country"],
                    "store_id": o["store_id"],
                    "status": st,
                    "funds_stage": fs,
                    "settlement_currency": o["settlement_currency"] or o["order_currency"],
                }
            )

        # Ledger entries
        l_sql = "SELECT * FROM ledger_entries"
        l_params: list[Any] = []
        if as_of_key is not None:
            l_sql += " WHERE recorded_at_key <= ?"
            l_params.append(as_of_key)
        l_sql += " ORDER BY seq ASC"
        ledger_rows = conn.execute(l_sql, l_params).fetchall()

        ledger_out = []
        entity_ccy_pairs: set[tuple[str, str]] = set()
        for le in ledger_rows:
            ccy = le["currency"]
            if le["merchant_id"]:
                entity_ccy_pairs.add((le["merchant_id"], ccy))
            if le["agent_id"]:
                entity_ccy_pairs.add((le["agent_id"], ccy))
            if le["rider_id"]:
                entity_ccy_pairs.add((le["rider_id"], ccy))
            entity_ccy_pairs.add(("PLATFORM", ccy))
            entity_ccy_pairs.add(("TAX", ccy))
            country = le["country"] or order_country_map.get(le["order_id"]) or ""
            ledger_out.append(
                {
                    "entry_id": le["entry_id"],
                    "order_id": le["order_id"],
                    "entry_type": le["entry_type"],
                    "country": country,
                    "period": le["period"],
                    "currency": ccy,
                    "merchant_id": le["merchant_id"],
                    "agent_id": le["agent_id"],
                    "rider_id": le["rider_id"],
                    "merchant_delta": le["merchant_delta"],
                    "platform_delta": le["platform_delta"],
                    "agent_delta": le["agent_delta"],
                    "rider_delta": le["rider_delta"],
                    "tax_delta": le["tax_delta"],
                    "customer_cash_delta": le["customer_cash_delta"],
                    "occurred_at": le["occurred_at"],
                    "recorded_at": le["recorded_at"],
                }
            )

        # Disputes & withdrawals contribute entity_ccy_pairs too
        d_sql = "SELECT merchant_id, currency FROM disputes"
        d_params: list[Any] = []
        if as_of_key is not None:
            d_sql += " WHERE open_recorded_at_key <= ?"
            d_params.append(as_of_key)
        for dr in conn.execute(d_sql, d_params).fetchall():
            entity_ccy_pairs.add((dr["merchant_id"], dr["currency"]))

        w_sql = "SELECT * FROM withdrawals"
        w_params: list[Any] = []
        if as_of_key is not None:
            w_sql += " WHERE recorded_at_key <= ?"
            w_params.append(as_of_key)
        w_sql += " ORDER BY requested_at_key ASC, withdrawal_id ASC"
        wd_rows = conn.execute(w_sql, w_params).fetchall()
        wd_out = []
        for w in wd_rows:
            entity_ccy_pairs.add((w["entity_id"], w["currency"]))
            if as_of_key is not None:
                if w["returned_at_key"] and w["returned_at_key"] <= as_of_key:
                    wst = "RETURNED"
                elif w["reconciled_at_key"] and w["reconciled_at_key"] <= as_of_key:
                    wst = "RECONCILED"
                else:
                    wst = "PENDING"
            else:
                wst = w["status"]
            wd_out.append(
                {
                    "withdrawal_id": w["withdrawal_id"],
                    "entity_id": w["entity_id"],
                    "amount": w["amount"],
                    "currency": w["currency"],
                    "payout_currency": w["payout_currency"],
                    "payout_amount": w["payout_amount"],
                    "status": wst,
                }
            )

        # Accounts
        accounts_out = []
        for eid, ccy in sorted(entity_ccy_pairs):
            dec = get_currency_decimals(conn, ccy)
            bal = compute_entity_balances_in_tx(conn, eid, ccy, as_of_key=as_of_key)
            accounts_out.append(
                {
                    "entity_id": eid,
                    "currency": ccy,
                    "pending_balance": fmt_money(bal["pending_balance"], dec),
                    "settled_balance": fmt_money(bal["settled_balance"], dec),
                    "frozen_balance": fmt_money(bal["frozen_balance"], dec),
                    "debt_balance": fmt_money(bal["debt_balance"], dec),
                    "withdrawn_total": fmt_money(bal["withdrawn_total"], dec),
                    "pending_withdrawal": fmt_money(bal["pending_withdrawal"], dec),
                    "available_balance": fmt_money(bal["available_balance"], dec),
                }
            )

        # Campaigns
        c_sql = "SELECT * FROM campaigns"
        c_params: list[Any] = []
        if as_of_key is not None:
            c_sql += " WHERE recorded_at_key <= ?"
            c_params.append(as_of_key)
        c_sql += " ORDER BY campaign_id ASC"
        camp_out = []
        for c in conn.execute(c_sql, c_params).fetchall():
            dec = get_currency_decimals(conn, c["currency"])
            cap = Decimal(c["budget_cap"])
            if as_of_key is not None:
                u_rows = conn.execute(
                    "SELECT subsidy_amount FROM campaign_usages WHERE campaign_id = ? AND recorded_at_key <= ?",
                    (c["campaign_id"], as_of_key),
                ).fetchall()
                used = sum((Decimal(u["subsidy_amount"]) for u in u_rows), ZERO)
            else:
                used = Decimal(c["budget_used"])
            camp_out.append(
                {
                    "campaign_id": c["campaign_id"],
                    "currency": c["currency"],
                    "budget_cap": fmt_money(cap, dec),
                    "budget_used": fmt_money(used, dec),
                    "budget_remaining": fmt_money(cap - used, dec),
                }
            )

        # Closed periods
        cp_sql = "SELECT country, period, closed_at FROM closed_periods"
        cp_params: list[Any] = []
        if as_of_key is not None:
            cp_sql += " WHERE closed_at_key <= ?"
            cp_params.append(as_of_key)
        cp_sql += " ORDER BY country ASC, period ASC"
        closed_out = [
            {"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
            for r in conn.execute(cp_sql, cp_params).fetchall()
        ]

        # Bank statements
        bs_sql = "SELECT * FROM bank_statements"
        bs_params: list[Any] = []
        if as_of_key is not None:
            bs_sql += " WHERE recorded_at_key <= ?"
            bs_params.append(as_of_key)
        bs_sql += " ORDER BY id ASC"
        bs_out = [
            {
                "bank_txn_id": r["bank_txn_id"],
                "entity_id": r["entity_id"],
                "currency": r["currency"],
                "paid_amount": r["paid_amount"],
                "bank_fee": r["bank_fee"],
                "status": r["status"],
            }
            for r in conn.execute(bs_sql, bs_params).fetchall()
        ]

        # Pending out-of-order queue
        po_sql = "SELECT event_id, order_id, event_type, recorded_at_key FROM pending_order_events"
        po_params: list[Any] = []
        if as_of_key is not None:
            po_sql += " WHERE recorded_at_key <= ?"
            po_params.append(as_of_key)
        po_sql += " ORDER BY id ASC"
        po_out = [
            {
                "event_id": r["event_id"],
                "order_id": r["order_id"],
                "event_type": r["event_type"],
                "recorded_at_key": r["recorded_at_key"],
            }
            for r in conn.execute(po_sql, po_params).fetchall()
        ]

    return 200, {
        "ok": True,
        "as_of": as_of_raw if as_of_raw else None,
        "orders": orders_out,
        "ledger_entries": ledger_out,
        "accounts": accounts_out,
        "campaigns": camp_out,
        "closed_periods": closed_out,
        "withdrawals": wd_out,
        "bank_statements": bs_out,
        "pending_out_of_order": po_out,
    }
