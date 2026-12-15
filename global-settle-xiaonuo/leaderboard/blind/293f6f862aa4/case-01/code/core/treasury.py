# -*- coding: utf-8 -*-
"""多主体提现风控拦截、含费银行水单容差/子集自动凑单对账、乱序补偿与银行退汇重入账服务。"""
from __future__ import annotations

from decimal import Decimal
import json
from typing import Any

from core.accounts import (
    _load_account_row,
    apply_settled_credit_repaying_debt,
    apply_settled_deduction_with_debt,
    compute_available_from_pools,
    record_pool_deltas,
)
from core.fx_transfer import lookup_fx_quote
from core.periods import log_ooo_arrival, mark_ooo_resolved, resolve_posting_period
from core.rules import get_currency_decimals
from core.utils import BizError, fmt_fx, fmt_money, parse_iso_ts, quantize_money, to_dec, ts_to_period
from db import FaultInjectedError, TrackedConnection


def _resolve_entity_country_and_role(
    conn: TrackedConnection,
    entity_id: str,
    currency: str,
) -> tuple[str, str, str]:
    """返回 (country, entity_role, parent_agent_id)。"""
    org_row = conn.execute(
        "SELECT node_type, parent_id, country FROM org_changes WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
        (entity_id,),
    ).fetchone()
    if org_row is not None:
        ntype = str(org_row["node_type"])
        agent_id = str(org_row["parent_id"] or "") if ntype == "MERCHANT" else (entity_id if ntype == "AGENT" else "")
        return str(org_row["country"]), ntype, agent_id

    rider_row = conn.execute(
        "SELECT country, agent_id FROM rider_versions WHERE rider_id = ? ORDER BY seq DESC LIMIT 1",
        (entity_id,),
    ).fetchone()
    if rider_row is not None:
        return str(rider_row["country"]), "RIDER", str(rider_row["agent_id"])

    rule_row = conn.execute(
        "SELECT country FROM settlement_rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
        (currency,),
    ).fetchone()
    cc = str(rule_row["country"]) if rule_row is not None else "GLOBAL"
    return cc, "MERCHANT", ""


def _find_exact_payout_subset(
    candidates: list[Any],
    target_amount: Decimal,
    decimals: int,
) -> list[Any] | None:
    """按申请时间确定性顺序搜索第一个满足 sum(payout_amount) == target_amount 的提现单子集。"""
    if not candidates or target_amount <= Decimal("0"):
        return None
    scale = 10 ** int(decimals)
    target_units = int(round(target_amount * scale))
    vals = [int(round(Decimal(w["payout_amount"]) * scale)) for w in candidates]
    n = len(vals)

    suffix_sums = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sums[i] = suffix_sums[i + 1] + vals[i]

    if suffix_sums[0] < target_units:
        return None

    dead_states: set[tuple[int, int]] = set()
    chosen_indices: list[int] = []

    def _dfs(idx: int, rem: int) -> bool:
        if rem == 0:
            return True
        if idx >= n or rem < 0 or suffix_sums[idx] < rem:
            return False
        state = (idx, rem)
        if state in dead_states:
            return False

        # 优先选择靠前的提现单，确保确定性顺序命中
        if vals[idx] <= rem:
            chosen_indices.append(idx)
            if _dfs(idx + 1, rem - vals[idx]):
                return True
            chosen_indices.pop()

        if _dfs(idx + 1, rem):
            return True

        dead_states.add(state)
        return False

    if _dfs(0, target_units):
        return [candidates[i] for i in chosen_indices]
    return None


def _mark_withdrawals_reconciled(
    conn: TrackedConnection,
    w_rows: list[Any],
    bank_txn_id: str,
    recorded_at: str,
    rec_ts: int,
) -> None:
    for w in w_rows:
        wid = str(w["withdrawal_id"])
        amt = Decimal(w["amount"])
        ccy = str(w["currency"])
        dec = int(w["currency_decimals"])
        record_pool_deltas(
            conn,
            entity_id=str(w["entity_id"]),
            currency=ccy,
            decimals=dec,
            ref_type="WITHDRAWAL_RECONCILE",
            ref_id=wid,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
            d_pending_wd=-amt,
            d_withdrawn=amt,
        )
        conn.execute(
            """
            UPDATE withdrawals SET
                status = 'RECONCILED',
                reconciled_recorded_at_ts = ?,
                bank_txn_id = ?
            WHERE withdrawal_id = ?
            """,
            (rec_ts, bank_txn_id, wid),
        )


def _try_match_statement_against_db(
    conn: TrackedConnection,
    *,
    entity_id: str,
    payout_ccy: str,
    payout_decimals: int,
    target_debit: Decimal,
    explicit_wids: list[str] | None,
    bank_txn_id: str,
    recorded_at: str,
    rec_ts: int,
) -> tuple[str, list[str]]:
    """执行单条水单核销：返回 (status, matched_withdrawal_ids)。"""
    if explicit_wids is not None and len(explicit_wids) > 0:
        w_rows: list[Any] = []
        for wid in explicit_wids:
            row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if row is None:
                # 存在尚未到达系统的乱序提现单 -> 暂存 UNMATCHED
                return "UNMATCHED", []
            w_rows.append(row)

        # 全部提现单均已存在：校验主体、打款币种、PENDING 状态与金额总和
        for w in w_rows:
            if (
                str(w["entity_id"]) != entity_id
                or str(w["payout_currency"]) != payout_ccy
                or str(w["status"]) != "PENDING"
            ):
                return "MISMATCH", []

        sum_payout = quantize_money(
            sum((Decimal(w["payout_amount"]) for w in w_rows), Decimal("0")),
            payout_decimals,
        )
        if sum_payout != target_debit:
            return "MISMATCH", []

        _mark_withdrawals_reconciled(conn, w_rows, bank_txn_id, recorded_at, rec_ts)
        return "MATCHED", list(explicit_wids)

    # 未指定 withdrawal_ids：在同主体同打款币种的 PENDING 提现单中自动凑单匹配
    candidates = conn.execute(
        """
        SELECT * FROM withdrawals
        WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
        ORDER BY requested_at_ts ASC, withdrawal_id ASC
        """,
        (entity_id, payout_ccy),
    ).fetchall()
    matched = _find_exact_payout_subset(list(candidates), target_debit, payout_decimals)
    if matched is None:
        return "UNMATCHED", []

    matched_ids = [str(w["withdrawal_id"]) for w in matched]
    _mark_withdrawals_reconciled(conn, matched, bank_txn_id, recorded_at, rec_ts)
    return "MATCHED", matched_ids


def _try_compensate_unmatched_statements(
    conn: TrackedConnection,
    entity_id: str,
    payout_ccy: str,
    recorded_at: str,
    rec_ts: int,
) -> None:
    """当新提现单到达时，扫描并自动配平早先乱序到达且处于 UNMATCHED 状态的银行回单。"""
    unmatched_rows = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
        ORDER BY seq ASC
        """,
        (entity_id, payout_ccy),
    ).fetchall()

    for bs in unmatched_rows:
        b_id = str(bs["bank_txn_id"])
        dec = int(bs["decimals"])
        target_debit = Decimal(bs["total_debit"])
        req_wids = json.loads(bs["requested_wids_json"]) if bs["requested_wids_json"] else None
        new_status, matched_ids = _try_match_statement_against_db(
            conn,
            entity_id=entity_id,
            payout_ccy=payout_ccy,
            payout_decimals=dec,
            target_debit=target_debit,
            explicit_wids=req_wids,
            bank_txn_id=b_id,
            recorded_at=recorded_at,
            rec_ts=rec_ts,
        )
        if new_status != "UNMATCHED":
            conn.execute(
                """
                UPDATE bank_statements SET
                    status = ?,
                    matched_wids_json = ?,
                    matched_recorded_at_ts = ?
                WHERE bank_txn_id = ?
                """,
                (new_status, json.dumps(matched_ids, ensure_ascii=False), rec_ts, b_id),
            )
            mark_ooo_resolved(conn, f"BS:{b_id}", rec_ts)


def request_withdrawal(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    entity_id = str(payload.get("entity_id") or "").strip()
    currency = str(payload.get("currency") or "").strip().upper()
    raw_payout_ccy = payload.get("payout_currency")
    payout_currency = (
        str(raw_payout_ccy).strip().upper()
        if raw_payout_ccy is not None and str(raw_payout_ccy).strip()
        else currency
    )
    requested_at = str(payload.get("requested_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or requested_at).strip()

    if not withdrawal_id or not entity_id or not currency or not requested_at:
        raise BizError(400, "INVALID_WITHDRAWAL", "withdrawal_id, entity_id, currency, requested_at 不能为空")

    decimals = get_currency_decimals(conn, currency)
    payout_decimals = get_currency_decimals(conn, payout_currency)
    amount = quantize_money(
        to_dec(payload.get("amount"), "amount", allow_neg=False, allow_zero=False),
        decimals,
    )
    req_ts = parse_iso_ts(requested_at, "requested_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()
    if existing is not None:
        if existing["entity_id"] != entity_id or Decimal(existing["amount"]) != amount:
            raise BizError(409, "WITHDRAWAL_ID_CONFLICT", "withdrawal_id 已存在且主体或金额不一致")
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

    # 风控拦截：穿仓欠款未清或可用余额不足一律 409
    pools = _load_account_row(conn, entity_id, currency)
    if pools["debt_balance"] > Decimal("0"):
        raise BizError(409, "UNPAID_DEBT_EXISTS", f"主体 {entity_id} 存在未结清欠款 {pools['debt_balance']}，禁止提现")
    available = compute_available_from_pools(pools)
    if amount > available:
        raise BizError(
            409,
            "INSUFFICIENT_AVAILABLE_BALANCE",
            f"提现金额 {amount} 超过当前可用余额 {available}",
        )

    # 跨币种换汇点差计算
    if payout_currency == currency:
        eff_rate = Decimal("1")
        spread_bps = 0
        payout_amount = quantize_money(amount, payout_decimals)
    else:
        req_date = requested_at[:10]
        fx_info = lookup_fx_quote(conn, currency, payout_currency, req_date, rec_ts)
        if fx_info is None:
            fx_info = lookup_fx_quote(conn, currency, payout_currency, req_date)
        if fx_info is None:
            raise BizError(409, "FX_RATE_NOT_FOUND", f"缺少换汇牌价 {currency}->{payout_currency} ({req_date})")
        eff_rate = fx_info["effective_rate_after_spread"]
        spread_bps = int(fx_info["spread_bps"])
        payout_amount = quantize_money(amount * eff_rate, payout_decimals)

    country, _, _ = _resolve_entity_country_and_role(conn, entity_id, currency)

    # 锁定本金：从 settled_balance 转入 pending_withdrawal
    record_pool_deltas(
        conn,
        entity_id=entity_id,
        currency=currency,
        decimals=decimals,
        ref_type="WITHDRAWAL_REQUEST",
        ref_id=withdrawal_id,
        recorded_at=recorded_at,
        recorded_at_ts=rec_ts,
        d_settled=-amount,
        d_pending_wd=amount,
    )

    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, country, amount, currency, currency_decimals,
            payout_currency, payout_decimals, payout_amount, fx_rate_used, spread_bps_used,
            status, requested_at, requested_at_ts, requested_recorded_at, requested_recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            country,
            fmt_money(amount, decimals),
            currency,
            decimals,
            payout_currency,
            payout_decimals,
            fmt_money(payout_amount, payout_decimals),
            fmt_fx(eff_rate),
            spread_bps,
            requested_at,
            req_ts,
            recorded_at,
            rec_ts,
        ),
    )

    # 触发乱序先到银行回单的自动补偿核销
    _try_compensate_unmatched_statements(conn, entity_id, payout_currency, recorded_at, rec_ts)

    cur_wd = conn.execute("SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": str(cur_wd["status"]),
        "amount": fmt_money(amount, decimals),
        "currency": currency,
        "payout_currency": payout_currency,
        "payout_amount": fmt_money(payout_amount, payout_decimals),
    }


def reconcile_bank_statements(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    batch_id = str(payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    recorded_at = str(payload.get("recorded_at") or "").strip()
    statements = payload.get("statements")

    if not batch_id or not recorded_at or not isinstance(statements, list):
        raise BizError(400, "INVALID_BATCH", "batch_id, recorded_at 与 statements 数组不能为空")

    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing_batch = conn.execute(
        "SELECT response_json FROM bank_statement_batches WHERE batch_id = ?",
        (batch_id,),
    ).fetchone()
    if existing_batch is not None:
        return 200, json.loads(existing_batch["response_json"])

    results: list[dict[str, Any]] = []

    for idx, stmt in enumerate(statements):
        if not isinstance(stmt, dict):
            if atomic:
                raise BizError(400, "INVALID_STATEMENT", f"statements[{idx}] 必须为对象")
            results.append({"bank_txn_id": f"INVALID_{idx}", "status": "ERROR", "matched_withdrawal_ids": []})
            continue

        sp_name = f"sp_stmt_{idx}"
        if not atomic:
            conn.raw_execute(f"SAVEPOINT {sp_name}")

        try:
            b_txn_id = str(stmt.get("bank_txn_id") or "").strip()
            ent_id = str(stmt.get("entity_id") or "").strip()
            ccy = str(stmt.get("currency") or "").strip().upper()
            paid_at = str(stmt.get("paid_at") or "").strip()
            if not b_txn_id or not ent_id or not ccy or not paid_at:
                raise BizError(400, "INVALID_STATEMENT_FIELDS", f"statements[{idx}] 缺少必填字段")

            dec = get_currency_decimals(conn, ccy)
            paid_amt = quantize_money(
                to_dec(stmt.get("paid_amount"), f"statements[{idx}].paid_amount", allow_neg=False, allow_zero=False),
                dec,
            )
            bank_fee = quantize_money(
                to_dec(stmt.get("bank_fee", "0"), f"statements[{idx}].bank_fee", allow_neg=False, allow_zero=True),
                dec,
            )
            total_debit = quantize_money(paid_amt + bank_fee, dec)
            paid_at_ts = parse_iso_ts(paid_at, f"statements[{idx}].paid_at")

            raw_wids = stmt.get("withdrawal_ids")
            if raw_wids is not None and not isinstance(raw_wids, list):
                raise BizError(400, "INVALID_WITHDRAWAL_IDS", "withdrawal_ids 必须为数组或 null")
            explicit_wids = [str(x).strip() for x in raw_wids if str(x).strip()] if raw_wids else None

            dup_bs = conn.execute(
                "SELECT status, matched_wids_json FROM bank_statements WHERE bank_txn_id = ?",
                (b_txn_id,),
            ).fetchone()
            if dup_bs is not None:
                results.append({
                    "bank_txn_id": b_txn_id,
                    "status": str(dup_bs["status"]),
                    "matched_withdrawal_ids": json.loads(dup_bs["matched_wids_json"] or "[]"),
                })
                if not atomic:
                    conn.raw_execute(f"RELEASE SAVEPOINT {sp_name}")
                continue

            status, matched_ids = _try_match_statement_against_db(
                conn,
                entity_id=ent_id,
                payout_ccy=ccy,
                payout_decimals=dec,
                target_debit=total_debit,
                explicit_wids=explicit_wids,
                bank_txn_id=b_txn_id,
                recorded_at=recorded_at,
                rec_ts=rec_ts,
            )

            conn.execute(
                """
                INSERT INTO bank_statements (
                    bank_txn_id, batch_id, entity_id, currency, decimals,
                    paid_amount, bank_fee, total_debit, paid_at, paid_at_ts,
                    requested_wids_json, matched_wids_json, status,
                    recorded_at, recorded_at_ts, matched_recorded_at_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    b_txn_id,
                    batch_id,
                    ent_id,
                    ccy,
                    dec,
                    fmt_money(paid_amt, dec),
                    fmt_money(bank_fee, dec),
                    fmt_money(total_debit, dec),
                    paid_at,
                    paid_at_ts,
                    json.dumps(explicit_wids, ensure_ascii=False) if explicit_wids is not None else None,
                    json.dumps(matched_ids, ensure_ascii=False),
                    status,
                    recorded_at,
                    rec_ts,
                    rec_ts if status == "MATCHED" else None,
                ),
            )
            if status == "UNMATCHED":
                log_ooo_arrival(
                    conn,
                    ooo_key=f"BS:{b_txn_id}",
                    event_type="BANK_STATEMENT_UNMATCHED",
                    target_id=b_txn_id,
                    recorded_at=recorded_at,
                    recorded_at_ts=rec_ts,
                )

            results.append({
                "bank_txn_id": b_txn_id,
                "status": status,
                "matched_withdrawal_ids": matched_ids,
            })
            if not atomic:
                conn.raw_execute(f"RELEASE SAVEPOINT {sp_name}")
        except FaultInjectedError:
            raise
        except BizError:
            if atomic:
                raise
            conn.raw_execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
            conn.raw_execute(f"RELEASE SAVEPOINT {sp_name}")
            results.append({
                "bank_txn_id": str(stmt.get("bank_txn_id") or f"ERR_{idx}"),
                "status": "INVALID",
                "matched_withdrawal_ids": [],
            })

    resp = {
        "ok": True,
        "batch_id": batch_id,
        "results": results,
    }
    conn.execute(
        """
        INSERT INTO bank_statement_batches (batch_id, recorded_at, recorded_at_ts, response_json)
        VALUES (?, ?, ?, ?)
        """,
        (batch_id, recorded_at, rec_ts, json.dumps(resp, ensure_ascii=False)),
    )
    return 200, resp


def process_bank_return(conn: TrackedConnection, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return_id = str(payload.get("return_id") or "").strip()
    withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
    reason = str(payload.get("reason") or "")
    returned_at = str(payload.get("returned_at") or "").strip()
    recorded_at = str(payload.get("recorded_at") or returned_at).strip()

    if not return_id or not withdrawal_id or not returned_at:
        raise BizError(400, "INVALID_BANK_RETURN", "return_id, withdrawal_id, returned_at 不能为空")

    ret_ts = parse_iso_ts(returned_at, "returned_at")
    rec_ts = parse_iso_ts(recorded_at, "recorded_at")

    existing_ret = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing_ret is not None:
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": existing_ret["withdrawal_id"],
            "status": "RETURNED",
            "return_fee": existing_ret["return_fee"],
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if wd is None:
        raise BizError(404, "WITHDRAWAL_NOT_FOUND", f"未知提现单: {withdrawal_id}")

    if wd["status"] == "RETURNED":
        raise BizError(409, "WITHDRAWAL_ALREADY_RETURNED", f"提现单 {withdrawal_id} 已被执行过退汇")

    entity_id = str(wd["entity_id"])
    ccy = str(wd["currency"])
    decimals = int(wd["currency_decimals"])
    principal = Decimal(wd["amount"])
    return_fee = quantize_money(
        to_dec(payload.get("return_fee", "0"), "return_fee", allow_neg=False, allow_zero=True),
        decimals,
    )

    # 1) 冲回提现占用池或已提现池
    if wd["status"] == "PENDING":
        record_pool_deltas(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            ref_type="BANK_RETURN_RELEASE_PENDING_WD",
            ref_id=return_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
            d_pending_wd=-principal,
        )
    else:
        record_pool_deltas(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            ref_type="BANK_RETURN_REVERSE_WITHDRAWN",
            ref_id=return_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
            d_withdrawn=-principal,
        )

    # 2) 原提现本金退回已结算池（自动优先冲抵已有欠款），再扣减银行退汇手续费（不足部分转入 debt_balance）
    apply_settled_credit_repaying_debt(
        conn,
        entity_id=entity_id,
        currency=ccy,
        decimals=decimals,
        credit_amount=principal,
        ref_type="BANK_RETURN_PRINCIPAL",
        ref_id=return_id,
        recorded_at=recorded_at,
        recorded_at_ts=rec_ts,
        from_pending=False,
    )
    if return_fee > Decimal("0"):
        apply_settled_deduction_with_debt(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            deduction_abs=return_fee,
            ref_type="BANK_RETURN_FEE",
            ref_id=return_id,
            recorded_at=recorded_at,
            recorded_at_ts=rec_ts,
        )

    # 3) 写入 BANK_RETURN_FEE 五方守恒总账分录（对应主体 -return_fee，customer_cash_delta -return_fee，跨关账期自动顺延）
    country, role, parent_agent = _resolve_entity_country_and_role(conn, entity_id, ccy)
    posting_period = resolve_posting_period(conn, country, ts_to_period(returned_at), recorded_at)
    zero_q = quantize_money(Decimal("0"), decimals)

    m_delta = -return_fee if role == "MERCHANT" else zero_q
    a_delta = -return_fee if role == "AGENT" else zero_q
    r_delta = -return_fee if role == "RIDER" else zero_q
    p_delta = -return_fee if role not in ("MERCHANT", "AGENT", "RIDER") else zero_q

    merch_col = entity_id if role == "MERCHANT" else ""
    agent_col = parent_agent if role in ("MERCHANT", "RIDER") else (entity_id if role == "AGENT" else "")
    rider_col = entity_id if role == "RIDER" else ""

    cur = conn.execute(
        """
        INSERT INTO ledger_entries (
            entry_id, order_id, entry_type, country, period, currency, decimals, store_id,
            merchant_id, agent_id, rider_id,
            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
            tax_breakdown_delta_json, occurred_at, occurred_at_ts, recorded_at, recorded_at_ts, explanation
        ) VALUES (NULL, ?, 'BANK_RETURN_FEE', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?, ?)
        """,
        (
            withdrawal_id,
            country,
            posting_period,
            ccy,
            decimals,
            merch_col,
            agent_col,
            rider_col,
            fmt_money(m_delta, decimals),
            fmt_money(p_delta, decimals),
            fmt_money(a_delta, decimals),
            fmt_money(r_delta, decimals),
            fmt_money(zero_q, decimals),
            fmt_money(-return_fee, decimals),
            returned_at,
            ret_ts,
            recorded_at,
            rec_ts,
            f"Bank return fee ({reason})",
        ),
    )
    seq = int(cur.lastrowid)
    conn.execute("UPDATE ledger_entries SET entry_id = ? WHERE seq = ?", (f"LE_{seq:04d}", seq))

    conn.execute(
        "UPDATE withdrawals SET status = 'RETURNED', returned_recorded_at_ts = ? WHERE withdrawal_id = ?",
        (rec_ts, withdrawal_id),
    )
    conn.execute(
        """
        INSERT INTO bank_returns (
            return_id, withdrawal_id, return_fee, reason, returned_at, returned_at_ts, recorded_at, recorded_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (return_id, withdrawal_id, fmt_money(return_fee, decimals), reason, returned_at, ret_ts, recorded_at, rec_ts),
    )

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_money(return_fee, decimals),
    }
