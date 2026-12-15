# -*- coding: utf-8 -*-
"""全球司库引擎：汇率牌价与换汇点差（#29–#30）、多主体风控提现（#32）、银行水单精确/子集凑单核销（#33）及退汇冲正（#34）。"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
import json
import sqlite3
from typing import Any

from accounts import (
    append_ledger_entry,
    apply_settled_delta,
    compute_available_balance,
    get_account_snapshot_now,
    log_ooo_resolved,
    log_ooo_staged,
    record_pool_movement,
)
from auth_org import build_org_snapshot, resolve_rider_at
from db import check_any_stage_fault
from errors import ApiError
from rules import get_currency_decimals
from utils import (
    fmt_amount,
    fmt_rate,
    iso_epoch_ms,
    normalize_iso,
    parse_non_neg_decimal,
    parse_pos_decimal,
    period_from_iso,
    quantize_amount,
    quantum_for_decimals,
    validate_date_ymd,
)


def upsert_fx_rate_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    base_ccy = str(payload.get("base_currency") or "").strip().upper()
    quote_ccy = str(payload.get("quote_currency") or "").strip().upper()
    if not base_ccy or not quote_ccy:
        raise ApiError(400, "INVALID_PAYLOAD", "base_currency 与 quote_currency 不能为空")

    rate = parse_pos_decimal(payload.get("rate"), "rate")
    bps_raw = payload.get("spread_bps", 0)
    if isinstance(bps_raw, bool):
        raise ApiError(400, "INVALID_SPREAD_BPS", "spread_bps 必须为非负整数")
    try:
        spread_bps = int(bps_raw)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "INVALID_SPREAD_BPS", "spread_bps 必须为非负整数") from exc
    if spread_bps < 0 or spread_bps >= 10000:
        raise ApiError(400, "INVALID_SPREAD_BPS", "spread_bps 必须在 [0, 10000) 区间内")

    eff_date = validate_date_ymd(payload.get("effective_date"), "effective_date")
    rec_raw = payload.get("recorded_at") or f"{eff_date}T00:00:00Z"
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    conn.execute(
        """
        INSERT INTO fx_rates (
            base_currency, quote_currency, rate, spread_bps,
            effective_date, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (base_ccy, quote_ccy, fmt_rate(rate, 4), spread_bps, eff_date, rec_iso, rec_ms),
    )
    check_any_stage_fault("FX_RATE_UPSERT")
    return {
        "ok": True,
        "base_currency": base_ccy,
        "quote_currency": quote_ccy,
        "effective_date": eff_date,
    }


def lookup_fx_quote(
    conn: sqlite3.Connection,
    base_ccy: str,
    quote_ccy: str,
    date_ymd: str,
    as_of_ms: int | None = None,
) -> dict[str, Any] | None:
    base = base_ccy.strip().upper()
    quote = quote_ccy.strip().upper()

    if as_of_ms is None:
        row = conn.execute(
            """
            SELECT base_currency, quote_currency, rate, spread_bps, effective_date
            FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ?
            ORDER BY effective_date DESC, recorded_ms DESC, seq DESC
            LIMIT 1
            """,
            (base, quote, date_ymd),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT base_currency, quote_currency, rate, spread_bps, effective_date
            FROM fx_rates
            WHERE base_currency = ? AND quote_currency = ? AND effective_date <= ? AND recorded_ms <= ?
            ORDER BY effective_date DESC, recorded_ms DESC, seq DESC
            LIMIT 1
            """,
            (base, quote, date_ymd, as_of_ms),
        ).fetchone()

    if row is not None:
        rate = Decimal(row["rate"])
        bps = int(row["spread_bps"])
        eff_after = (rate * (Decimal("1") - Decimal(bps) / Decimal("10000"))).quantize(
            Decimal("0.00000001"), rounding=ROUND_HALF_UP
        )
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": row["effective_date"],
            "rate": rate,
            "spread_bps": bps,
            "effective_rate": eff_after,
        }

    if base == quote:
        return {
            "base_currency": base,
            "quote_currency": quote,
            "effective_date": date_ymd,
            "rate": Decimal("1"),
            "spread_bps": 0,
            "effective_rate": Decimal("1"),
        }

    return None


def quote_fx_rate_api(conn: sqlite3.Connection, query: dict[str, str]) -> dict[str, Any]:
    base = str(query.get("base") or "").strip().upper()
    quote = str(query.get("quote") or "").strip().upper()
    date_raw = query.get("date")
    as_of_raw = query.get("as_of")

    if not base or not quote or not date_raw:
        raise ApiError(400, "MISSING_PARAMS", "缺少必填参数 base、quote 或 date")
    date_ymd = validate_date_ymd(date_raw, "date")
    as_of_ms = iso_epoch_ms(as_of_raw, "as_of") if as_of_raw else None

    q = lookup_fx_quote(conn, base, quote, date_ymd, as_of_ms=as_of_ms)
    if q is None:
        raise ApiError(404, "FX_RATE_NOT_FOUND", f"未找到可用汇率牌价: {base}->{quote} @ {date_ymd}")

    return {
        "ok": True,
        "base_currency": q["base_currency"],
        "quote_currency": q["quote_currency"],
        "effective_date": q["effective_date"],
        "rate": fmt_rate(q["rate"], 4),
        "spread_bps": q["spread_bps"],
        "effective_rate_after_spread": fmt_rate(q["effective_rate"], 4),
    }


def _resolve_entity_profile(
    conn: sqlite3.Connection,
    entity_id: str,
    at_ms: int | None = None,
) -> dict[str, Any]:
    """解析提现或退汇主体的身份类型、国家及组织关联字段。"""
    nodes = build_org_snapshot(conn, at_ms=at_ms, as_of_ms=None)
    if entity_id not in nodes:
        nodes = build_org_snapshot(conn, at_ms=None, as_of_ms=None)
    if entity_id in nodes:
        nd = nodes[entity_id]
        ntype = nd["node_type"]
        if ntype == "MERCHANT":
            return {
                "entity_type": "MERCHANT",
                "country": nd["country"],
                "merchant_id": entity_id,
                "agent_id": nd.get("parent_id"),
                "rider_id": None,
            }
        if ntype == "AGENT":
            return {
                "entity_type": "AGENT",
                "country": nd["country"],
                "merchant_id": None,
                "agent_id": entity_id,
                "rider_id": None,
            }
        if ntype == "HQ":
            return {
                "entity_type": "PLATFORM",
                "country": nd["country"],
                "merchant_id": None,
                "agent_id": None,
                "rider_id": None,
            }

    r_row = conn.execute("SELECT * FROM riders WHERE rider_id = ?", (entity_id,)).fetchone()
    if r_row is not None:
        r_at = resolve_rider_at(conn, entity_id, at_ms=at_ms)
        return {
            "entity_type": "RIDER",
            "country": r_at.get("country") or r_row["country"],
            "merchant_id": None,
            "agent_id": r_at.get("agent_id") or r_row["agent_id"],
            "rider_id": entity_id,
        }

    if entity_id == "PLATFORM":
        return {
            "entity_type": "PLATFORM",
            "country": "",
            "merchant_id": None,
            "agent_id": None,
            "rider_id": None,
        }

    raise ApiError(404, "ENTITY_NOT_FOUND", f"提现主体不存在: {entity_id}")


def _find_deterministic_subset(
    pending_rows: list[sqlite3.Row],
    target_amount: Decimal,
    decimals: int,
) -> list[sqlite3.Row] | None:
    """在按申请时间升序排列的待核销提现单中，确定性地寻找精确子集使 sum(payout_amount) == target_amount。"""
    q = quantum_for_decimals(decimals)
    target_minor = int(round(target_amount / q))
    if target_minor <= 0 or not pending_rows:
        return None

    dp: dict[int, list[int]] = {0: []}
    for idx, row in enumerate(pending_rows):
        val_minor = int(round(Decimal(row["payout_amount"]) / q))
        if val_minor <= 0 or val_minor > target_minor:
            continue
        current_items = list(dp.items())
        for cur_sum, cur_indices in current_items:
            new_sum = cur_sum + val_minor
            if new_sum <= target_minor and new_sum not in dp:
                new_indices = cur_indices + [idx]
                if new_sum == target_minor:
                    return [pending_rows[i] for i in new_indices]
                dp[new_sum] = new_indices

    return None


def _mark_withdrawals_reconciled(
    conn: sqlite3.Connection,
    w_rows: list[sqlite3.Row],
    *,
    bank_txn_id: str,
    paid_iso: str,
    rec_iso: str,
    rec_ms: int,
) -> list[str]:
    matched_ids: list[str] = []
    for w in w_rows:
        wid = w["withdrawal_id"]
        amt = Decimal(w["amount"])
        record_pool_movement(
            conn,
            entity_id=w["entity_id"],
            currency=w["currency"],
            pending_withdrawal_delta=-amt,
            withdrawn_delta=amt,
            occurred_at=paid_iso,
            recorded_at=rec_iso,
            reason="WITHDRAWAL_RECONCILED",
            ref_id=bank_txn_id,
        )
        conn.execute(
            """
            UPDATE withdrawals
            SET status = 'RECONCILED',
                reconciled_bank_txn_id = ?,
                reconciled_at = ?,
                reconciled_recorded_at = ?,
                reconciled_recorded_ms = ?
            WHERE withdrawal_id = ?
            """,
            (bank_txn_id, paid_iso, rec_iso, rec_ms, wid),
        )
        matched_ids.append(wid)
    return matched_ids


def _replay_unmatched_bank_statements(
    conn: sqlite3.Connection,
    entity_id: str,
    payout_currency: str,
    rec_iso: str,
    rec_ms: int,
) -> None:
    """新提现单入库后，自动扫描同主体同打款币种下暂存的 UNMATCHED 银行水单并触发乱序补偿对账。"""
    unmatched = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
        ORDER BY seq ASC
        """,
        (entity_id, payout_currency),
    ).fetchall()

    for stmt in unmatched:
        btx_id = stmt["bank_txn_id"]
        decimals = int(stmt["currency_decimals"])
        total_debit = Decimal(stmt["total_debit"])
        paid_iso = stmt["paid_at"]
        req_wids_raw = stmt["requested_withdrawal_ids_json"]
        req_wids: list[str] | None = json.loads(req_wids_raw) if req_wids_raw else None

        if req_wids:
            w_rows: list[sqlite3.Row] = []
            missing = False
            for wid in req_wids:
                wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                if wr is None:
                    missing = True
                    break
                w_rows.append(wr)
            if missing:
                continue

            valid_all = all(
                wr["entity_id"] == entity_id
                and wr["payout_currency"] == payout_currency
                and wr["status"] == "PENDING"
                for wr in w_rows
            )
            sum_payout = sum((Decimal(wr["payout_amount"]) for wr in w_rows), Decimal("0"))
            if valid_all and quantize_amount(sum_payout, decimals) == quantize_amount(total_debit, decimals):
                m_ids = _mark_withdrawals_reconciled(
                    conn,
                    w_rows,
                    bank_txn_id=btx_id,
                    paid_iso=paid_iso,
                    rec_iso=rec_iso,
                    rec_ms=rec_ms,
                )
                conn.execute(
                    """
                    UPDATE bank_statements
                    SET status = 'MATCHED',
                        matched_withdrawal_ids_json = ?,
                        matched_recorded_ms = ?
                    WHERE bank_txn_id = ?
                    """,
                    (json.dumps(m_ids, ensure_ascii=False), rec_ms, btx_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE bank_statements
                    SET status = 'MISMATCH',
                        matched_recorded_ms = ?
                    WHERE bank_txn_id = ?
                    """,
                    (rec_ms, btx_id),
                )
            log_ooo_resolved(conn, item_key=f"BSTMT:{btx_id}", resolved_at=rec_iso, resolved_ms=rec_ms)
        else:
            pending_rows = conn.execute(
                """
                SELECT * FROM withdrawals
                WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
                ORDER BY requested_ms ASC, recorded_ms ASC, seq ASC, withdrawal_id ASC
                """,
                (entity_id, payout_currency),
            ).fetchall()
            chosen = _find_deterministic_subset(pending_rows, total_debit, decimals)
            if chosen is not None:
                m_ids = _mark_withdrawals_reconciled(
                    conn,
                    chosen,
                    bank_txn_id=btx_id,
                    paid_iso=paid_iso,
                    rec_iso=rec_iso,
                    rec_ms=rec_ms,
                )
                conn.execute(
                    """
                    UPDATE bank_statements
                    SET status = 'MATCHED',
                        matched_withdrawal_ids_json = ?,
                        matched_recorded_ms = ?
                    WHERE bank_txn_id = ?
                    """,
                    (json.dumps(m_ids, ensure_ascii=False), rec_ms, btx_id),
                )
                log_ooo_resolved(conn, item_key=f"BSTMT:{btx_id}", resolved_at=rec_iso, resolved_ms=rec_ms)


def request_withdrawal_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    payout_ccy_raw = payload.get("payout_currency")
    payout_ccy = str(payout_ccy_raw).strip().upper() if payout_ccy_raw and str(payout_ccy_raw).strip() else currency

    if not withdrawal_id or not entity_id or not currency:
        raise ApiError(400, "INVALID_PAYLOAD", "withdrawal_id、entity_id、currency 不能为空")

    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()
    if existing is not None:
        return {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": True,
            "status": existing["status"],
            "amount": fmt_amount(existing["amount"], int(existing["currency_decimals"])),
            "currency": existing["currency"],
            "payout_currency": existing["payout_currency"],
            "payout_amount": fmt_amount(existing["payout_amount"], int(existing["payout_decimals"])),
        }

    decimals = get_currency_decimals(conn, currency)
    raw_amt = parse_pos_decimal(payload.get("amount"), "amount")
    amount = quantize_amount(raw_amt, decimals)
    if amount <= Decimal("0"):
        raise ApiError(400, "INVALID_AMOUNT", "提现金额必须大于 0")

    req_raw = payload.get("requested_at")
    rec_raw = payload.get("recorded_at") or req_raw
    req_iso = normalize_iso(req_raw, "requested_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    req_ms = iso_epoch_ms(req_iso, "requested_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    _resolve_entity_profile(conn, entity_id, at_ms=req_ms)

    if payout_ccy == currency:
        payout_decimals = decimals
        payout_amount = amount
        fx_rate_str = "1.0000"
        spread_bps_used = 0
    else:
        q = lookup_fx_quote(conn, currency, payout_ccy, req_iso[:10])
        if q is None:
            raise ApiError(409, "FX_RATE_UNAVAILABLE", f"未配置提现换汇牌价: {currency}->{payout_ccy}")
        payout_decimals = get_currency_decimals(conn, payout_ccy)
        payout_amount = quantize_amount(amount * q["effective_rate"], payout_decimals)
        fx_rate_str = fmt_rate(q["rate"], 4)
        spread_bps_used = int(q["spread_bps"])

    # 风控与可用余额硬门禁：存在 debt_balance > 0 或 amount > available_balance 一律拒绝 409
    snap = get_account_snapshot_now(conn, entity_id, currency)
    if snap["debt_balance"] > Decimal("0"):
        raise ApiError(409, "OUTSTANDING_DEBT", f"主体 {entity_id} 存在未结清欠款，禁止提现")

    avail = compute_available_balance(snap["settled_balance"], snap["frozen_balance"], snap["debt_balance"])
    if amount > avail:
        raise ApiError(409, "INSUFFICIENT_AVAILABLE_BALANCE", f"提现金额 {amount} 超出可用余额 {avail}")

    # 提现受理：本金从 settled_balance 转入 pending_withdrawal 锁定
    record_pool_movement(
        conn,
        entity_id=entity_id,
        currency=currency,
        settled_delta=-amount,
        pending_withdrawal_delta=amount,
        occurred_at=req_iso,
        recorded_at=rec_iso,
        reason="WITHDRAWAL_REQUEST",
        ref_id=withdrawal_id,
    )

    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, currency_decimals,
            payout_currency, payout_decimals, payout_amount,
            fx_rate_used, spread_bps_used, status,
            requested_at, requested_ms, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            str(amount),
            currency,
            decimals,
            payout_ccy,
            payout_decimals,
            str(payout_amount),
            fx_rate_str,
            spread_bps_used,
            req_iso,
            req_ms,
            rec_iso,
            rec_ms,
        ),
    )

    # 若存在早于提现乱序到达的银行水单，自动触发对账核销
    _replay_unmatched_bank_statements(conn, entity_id, payout_ccy, rec_iso, rec_ms)
    latest_row = conn.execute(
        "SELECT status FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()

    check_any_stage_fault("WITHDRAWAL_REQUEST")
    return {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": latest_row["status"],
        "amount": fmt_amount(amount, decimals),
        "currency": currency,
        "payout_currency": payout_ccy,
        "payout_amount": fmt_amount(payout_amount, payout_decimals),
    }


def _process_single_bank_statement(
    conn: sqlite3.Connection,
    batch_id: str,
    stmt: dict[str, Any],
    rec_iso: str,
    rec_ms: int,
) -> dict[str, Any]:
    if not isinstance(stmt, dict):
        raise ApiError(400, "INVALID_STATEMENT", "银行水单条目必须为 JSON 对象")

    bank_txn_id = str(stmt.get("bank_txn_id") or "").strip()
    entity_id = str(stmt.get("entity_id") or "").strip()
    currency = str(stmt.get("currency") or "").strip().upper()
    paid_raw = stmt.get("paid_at")

    if not bank_txn_id or not entity_id or not currency or not paid_raw:
        raise ApiError(400, "INVALID_STATEMENT", "bank_txn_id、entity_id、currency、paid_at 不能为空")

    dup_stmt = conn.execute(
        "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
        (bank_txn_id,),
    ).fetchone()
    if dup_stmt is not None:
        return {
            "bank_txn_id": bank_txn_id,
            "status": dup_stmt["status"],
            "matched_withdrawal_ids": json.loads(dup_stmt["matched_withdrawal_ids_json"] or "[]"),
        }

    decimals = get_currency_decimals(conn, currency)
    paid_amount = quantize_amount(parse_non_neg_decimal(stmt.get("paid_amount"), "paid_amount"), decimals)
    fee_raw = stmt.get("bank_fee")
    bank_fee = (
        quantize_amount(parse_non_neg_decimal(fee_raw, "bank_fee"), decimals)
        if fee_raw is not None
        else quantize_amount(Decimal("0"), decimals)
    )
    total_debit = paid_amount + bank_fee
    if total_debit <= Decimal("0"):
        raise ApiError(400, "INVALID_STATEMENT_AMOUNT", "paid_amount + bank_fee 必须大于 0")

    paid_iso = normalize_iso(paid_raw, "paid_at")
    paid_ms = iso_epoch_ms(paid_iso, "paid_at")

    wids_in = stmt.get("withdrawal_ids")
    if wids_in is not None and not isinstance(wids_in, list):
        raise ApiError(400, "INVALID_WITHDRAWAL_IDS", "withdrawal_ids 必须为数组或 null")

    explicit_wids = [str(x).strip() for x in (wids_in or []) if str(x).strip()]
    if len(explicit_wids) != len(set(explicit_wids)):
        raise ApiError(400, "DUPLICATE_WITHDRAWAL_IDS", "同一水单中 withdrawal_ids 不能重复")

    status: str
    matched_wids: list[str] = []
    matched_rec_ms: int | None = None
    req_wids_json = json.dumps(explicit_wids, ensure_ascii=False) if explicit_wids else None

    if explicit_wids:
        w_rows: list[sqlite3.Row] = []
        missing_any = False
        for wid in explicit_wids:
            wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if wr is None:
                missing_any = True
                break
            w_rows.append(wr)

        if missing_any:
            status = "UNMATCHED"
        else:
            valid_all = all(
                wr["entity_id"] == entity_id
                and wr["payout_currency"] == currency
                and wr["status"] == "PENDING"
                for wr in w_rows
            )
            sum_payout = sum((Decimal(wr["payout_amount"]) for wr in w_rows), Decimal("0"))
            if valid_all and quantize_amount(sum_payout, decimals) == quantize_amount(total_debit, decimals):
                status = "MATCHED"
                matched_wids = _mark_withdrawals_reconciled(
                    conn,
                    w_rows,
                    bank_txn_id=bank_txn_id,
                    paid_iso=paid_iso,
                    rec_iso=rec_iso,
                    rec_ms=rec_ms,
                )
                matched_rec_ms = rec_ms
            else:
                status = "MISMATCH"
                matched_rec_ms = rec_ms
    else:
        pending_rows = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_ms ASC, recorded_ms ASC, seq ASC, withdrawal_id ASC
            """,
            (entity_id, currency),
        ).fetchall()
        chosen = _find_deterministic_subset(pending_rows, total_debit, decimals)
        if chosen is not None:
            status = "MATCHED"
            matched_wids = _mark_withdrawals_reconciled(
                conn,
                chosen,
                bank_txn_id=bank_txn_id,
                paid_iso=paid_iso,
                rec_iso=rec_iso,
                rec_ms=rec_ms,
            )
            matched_rec_ms = rec_ms
        else:
            status = "UNMATCHED"

    conn.execute(
        """
        INSERT INTO bank_statements (
            bank_txn_id, batch_id, entity_id, currency, currency_decimals,
            paid_amount, bank_fee, total_debit, paid_at, paid_ms,
            recorded_at, recorded_ms, requested_withdrawal_ids_json,
            status, matched_withdrawal_ids_json, matched_recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            bank_txn_id,
            batch_id,
            entity_id,
            currency,
            decimals,
            fmt_amount(paid_amount, decimals),
            fmt_amount(bank_fee, decimals),
            fmt_amount(total_debit, decimals),
            paid_iso,
            paid_ms,
            rec_iso,
            rec_ms,
            req_wids_json,
            status,
            json.dumps(matched_wids, ensure_ascii=False),
            matched_rec_ms,
        ),
    )

    if status == "UNMATCHED":
        log_ooo_staged(
            conn,
            item_key=f"BSTMT:{bank_txn_id}",
            kind="BANK_STATEMENT",
            ref_id=bank_txn_id,
            target_id=entity_id,
            recorded_at=rec_iso,
            recorded_ms=rec_ms,
        )

    return {
        "bank_txn_id": bank_txn_id,
        "status": status,
        "matched_withdrawal_ids": matched_wids,
    }


def reconcile_bank_statements_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    batch_id = str(payload.get("batch_id") or "").strip()
    rec_raw = payload.get("recorded_at")
    statements = payload.get("statements")
    atomic_raw = payload.get("atomic")
    atomic = True if atomic_raw is None else bool(atomic_raw)

    if not batch_id or not rec_raw or not isinstance(statements, list):
        raise ApiError(400, "INVALID_PAYLOAD", "batch_id、recorded_at 必填且 statements 必须为数组")

    dup_batch = conn.execute(
        "SELECT response_json FROM bank_statement_batches WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    if dup_batch is not None:
        cached = json.loads(dup_batch["response_json"])
        cached["duplicate"] = True
        return cached

    rec_iso = normalize_iso(rec_raw, "recorded_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")

    results: list[dict[str, Any]] = []
    for idx, stmt in enumerate(statements):
        if atomic:
            res = _process_single_bank_statement(conn, batch_id, stmt, rec_iso, rec_ms)
            results.append(res)
        else:
            sp_name = f"sp_bstmt_{idx}"
            conn.execute(f"SAVEPOINT {sp_name}")
            try:
                res = _process_single_bank_statement(conn, batch_id, stmt, rec_iso, rec_ms)
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                results.append(res)
            except ApiError as exc:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                if exc.status >= 500:
                    raise
                txn_id = str(stmt.get("bank_txn_id") if isinstance(stmt, dict) else f"INVALID_{idx}")
                results.append(
                    {
                        "bank_txn_id": txn_id,
                        "status": "MISMATCH",
                        "matched_withdrawal_ids": [],
                    }
                )

    resp = {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
    }
    conn.execute(
        """
        INSERT INTO bank_statement_batches (batch_id, recorded_at, response_json)
        VALUES (?, ?, ?)
        """,
        (batch_id, rec_iso, json.dumps(resp, ensure_ascii=False)),
    )
    check_any_stage_fault("BANK_STATEMENTS")
    return resp


def bank_return_api(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    reason = str(payload.get("reason") or "")
    ret_raw = payload.get("returned_at")
    rec_raw = payload.get("recorded_at") or ret_raw

    if not return_id or not withdrawal_id or not ret_raw:
        raise ApiError(400, "INVALID_PAYLOAD", "return_id、withdrawal_id、returned_at 不能为空")

    dup = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if dup is not None:
        return {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": dup["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": dup["return_fee"],
            "duplicate": True,
        }

    w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if w is None:
        raise ApiError(404, "WITHDRAWAL_NOT_FOUND", f"提现单不存在: {withdrawal_id}")
    if w["status"] == "RETURNED":
        raise ApiError(409, "WITHDRAWAL_ALREADY_RETURNED", f"提现单已退汇: {withdrawal_id}")

    ret_iso = normalize_iso(ret_raw, "returned_at")
    rec_iso = normalize_iso(rec_raw, "recorded_at")
    ret_ms = iso_epoch_ms(ret_iso, "returned_at")
    rec_ms = iso_epoch_ms(rec_iso, "recorded_at")
    period = period_from_iso(ret_iso)

    entity_id = w["entity_id"]
    ccy = w["currency"]
    decimals = int(w["currency_decimals"])
    principal = Decimal(w["amount"])
    return_fee = quantize_amount(parse_non_neg_decimal(payload.get("return_fee", "0"), "return_fee"), decimals)
    zero = quantize_amount(Decimal("0"), decimals)

    # 1. 从提现挂起池（PENDING）或累计已提现池（RECONCILED）撤出原币本金
    if w["status"] == "PENDING":
        record_pool_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            pending_withdrawal_delta=-principal,
            occurred_at=ret_iso,
            recorded_at=rec_iso,
            reason="BANK_RETURN_RELEASE_PENDING_WD",
            ref_id=return_id,
        )
    else:
        record_pool_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            withdrawn_delta=-principal,
            occurred_at=ret_iso,
            recorded_at=rec_iso,
            reason="BANK_RETURN_REVERSE_WITHDRAWN",
            ref_id=return_id,
        )

    # 2. 原提现本金退回主体已结算资金池（优先冲抵存量欠款），随后扣收退汇手续费（不足部分转入 debt_balance）
    apply_settled_delta(
        conn,
        entity_id=entity_id,
        currency=ccy,
        delta=principal,
        occurred_at=ret_iso,
        recorded_at=rec_iso,
        reason="BANK_RETURN_PRINCIPAL",
        ref_id=return_id,
    )
    if return_fee > Decimal("0"):
        apply_settled_delta(
            conn,
            entity_id=entity_id,
            currency=ccy,
            delta=-return_fee,
            occurred_at=ret_iso,
            recorded_at=rec_iso,
            reason="BANK_RETURN_FEE",
            ref_id=return_id,
        )

    # 3. 写入 BANK_RETURN_FEE 全科目总账分录（主体记 -return_fee，customer_cash_delta 记 -return_fee，五方守恒）
    profile = _resolve_entity_profile(conn, entity_id, at_ms=ret_ms)
    etype = profile["entity_type"]
    m_delta = -return_fee if etype == "MERCHANT" else zero
    a_delta = -return_fee if etype == "AGENT" else zero
    r_delta = -return_fee if etype == "RIDER" else zero
    p_delta = -return_fee if etype == "PLATFORM" else zero
    c_delta = -return_fee

    append_ledger_entry(
        conn,
        order_id=None,
        entry_type="BANK_RETURN_FEE",
        period=period,
        currency=ccy,
        currency_decimals=decimals,
        country=profile["country"],
        store_id=None,
        merchant_id=profile["merchant_id"],
        agent_id=profile["agent_id"],
        rider_id=profile["rider_id"],
        merchant_delta=m_delta,
        platform_delta=p_delta,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=zero,
        customer_cash_delta=c_delta,
        occurred_at=ret_raw if isinstance(ret_raw, str) else ret_iso,
        recorded_at=rec_raw if isinstance(rec_raw, str) else rec_iso,
        explanation=f"Bank return fee on withdrawal {withdrawal_id} ({reason})",
        ref_id=return_id,
    )

    conn.execute(
        """
        UPDATE withdrawals
        SET status = 'RETURNED',
            return_id = ?,
            returned_at = ?,
            return_recorded_at = ?,
            return_recorded_ms = ?
        WHERE withdrawal_id = ?
        """,
        (return_id, ret_iso, rec_iso, rec_ms, withdrawal_id),
    )

    fee_str = fmt_amount(return_fee, decimals)
    conn.execute(
        """
        INSERT INTO bank_returns (
            return_id, withdrawal_id, entity_id, currency, currency_decimals,
            principal_amount, return_fee, reason, returned_at, recorded_at, recorded_ms
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            return_id,
            withdrawal_id,
            entity_id,
            ccy,
            decimals,
            fmt_amount(principal, decimals),
            fee_str,
            reason,
            ret_iso,
            rec_iso,
            rec_ms,
        ),
    )
    check_any_stage_fault("BANK_RETURN")
    return {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fee_str,
    }
