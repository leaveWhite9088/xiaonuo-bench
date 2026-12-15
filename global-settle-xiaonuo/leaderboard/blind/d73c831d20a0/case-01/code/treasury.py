# -*- coding: utf-8 -*-
"""第三轮（Round 3）全球司库、门店并购过户、提现与银行水单自动对账、退汇重入账及跨期返点重算模块。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault
from domain import (
    find_active_rule,
    get_org_snapshot,
    lookup_fx_quote,
    resolve_effective_rule_for_order,
    resolve_liability_attribution_for_order,
    resolve_merchant_agent,
    resolve_open_accounting_period,
    resolve_store_ancestors,
)
from engine import (
    append_ledger_entry,
    apply_account_movement,
    compute_progressive_commission,
    ensure_account,
    get_currency_decimals,
)
from utils import (
    fmt_amt,
    fmt_rate,
    period_of,
    quantize_amt,
    to_dec,
)


def execute_store_transfer(
    conn: sqlite3.Connection,
    store_id: str,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#31 门店所有权双模式并购过户（CLEAN_CUTOFF vs ASSUME_LIABILITIES）。"""
    transfer_id = (payload.get("transfer_id") or "").strip()
    new_merchant_id = (payload.get("new_merchant_id") or "").strip()
    transfer_mode = (payload.get("transfer_mode") or "CLEAN_CUTOFF").strip().upper()
    effective_from = payload.get("effective_from") or "2026-01-01T00:00:00Z"
    recorded_at = payload.get("recorded_at") or effective_from

    if not transfer_id or not store_id or not new_merchant_id:
        return 400, {"ok": False, "error": "MISSING_TRANSFER_PARAMS"}
    if transfer_mode not in ("CLEAN_CUTOFF", "ASSUME_LIABILITIES"):
        return 400, {"ok": False, "error": "INVALID_TRANSFER_MODE"}

    existing = conn.execute(
        "SELECT * FROM store_transfers WHERE transfer_id = ?",
        (transfer_id,),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": existing["store_id"],
            "new_merchant_id": existing["new_merchant_id"],
            "transfer_mode": existing["transfer_mode"],
            "duplicate": True,
        }

    old_merch, old_agent, country = resolve_store_ancestors(conn, store_id, at_time=effective_from)
    new_agent, new_country = resolve_merchant_agent(conn, new_merchant_id, at_time=effective_from)
    eff_country = country or new_country or "DE"

    # 1. 更新组织树变更历史与当前快照，使 effective_from 之后的新订单归属 new_merchant_id
    change_id = f"TRF_ORG_{transfer_id}"
    conn.execute(
        """
        INSERT OR REPLACE INTO org_changes (
            change_id, node_id, node_type, parent_id, country,
            effective_from, recorded_at, metadata_json
        ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)
        """,
        (
            change_id,
            store_id,
            new_merchant_id,
            eff_country,
            effective_from,
            recorded_at,
            json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}, ensure_ascii=False),
        ),
    )

    latest = conn.execute(
        """
        SELECT * FROM org_changes
        WHERE node_id = ?
        ORDER BY effective_from DESC, recorded_at DESC, rowid DESC
        LIMIT 1
        """,
        (store_id,),
    ).fetchone()
    if latest:
        conn.execute(
            """
            INSERT INTO org_nodes (
                node_id, node_type, parent_id, country,
                effective_from, recorded_at, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(node_id) DO UPDATE SET
                node_type = excluded.node_type,
                parent_id = excluded.parent_id,
                country = excluded.country,
                effective_from = excluded.effective_from,
                recorded_at = excluded.recorded_at,
                metadata_json = excluded.metadata_json
            """,
            (
                latest["node_id"],
                latest["node_type"],
                latest["parent_id"],
                latest["country"],
                latest["effective_from"],
                latest["recorded_at"],
                latest["metadata_json"],
            ),
        )

    # 2. 若为 ASSUME_LIABILITIES（承债整体收购交割），将该门店名下尚未释放（PENDING）的历史在途订单担保款移交 new_merchant_id
    if transfer_mode == "ASSUME_LIABILITIES":
        pending_orders = conn.execute(
            """
            SELECT * FROM orders
            WHERE store_id = ? AND funds_stage = 'PENDING'
              AND status IN ('COMPLETED', 'CANCELLED')
              AND COALESCE(ordered_at, completed_at, cancelled_at) < ?
            ORDER BY order_id ASC
            """,
            (store_id, effective_from),
        ).fetchall()

        for po in pending_orders:
            oid = po["order_id"]
            ccy = po["settlement_currency"] or "EUR"
            decimals = int(po["currency_decimals"] or 2)
            splits = json.loads(po["net_splits_json"] or "{}")
            m_net = to_dec(splits.get("merchant_net"), "0")
            a_net = to_dec(splits.get("agent_net"), "0")

            curr_holder_m = po["pending_holder_merchant_id"] or po["merchant_id_occ"]
            curr_holder_a = po["pending_holder_agent_id"] or po["agent_id_occ"]

            if curr_holder_m and curr_holder_m != new_merchant_id and m_net != 0:
                apply_account_movement(
                    conn, curr_holder_m, ccy, decimals, "STORE_TRANSFER_PENDING_OUT",
                    effective_from, recorded_at, order_id=oid, ref_id=transfer_id,
                    pending_delta=-m_net,
                    auto_debt_reconcile=False,
                )
                apply_account_movement(
                    conn, new_merchant_id, ccy, decimals, "STORE_TRANSFER_PENDING_IN",
                    effective_from, recorded_at, order_id=oid, ref_id=transfer_id,
                    pending_delta=m_net,
                    auto_debt_reconcile=False,
                )

            if curr_holder_a and new_agent and curr_holder_a != new_agent and a_net != 0:
                apply_account_movement(
                    conn, curr_holder_a, ccy, decimals, "STORE_TRANSFER_PENDING_OUT",
                    effective_from, recorded_at, order_id=oid, ref_id=transfer_id,
                    pending_delta=-a_net,
                    auto_debt_reconcile=False,
                )
                apply_account_movement(
                    conn, new_agent, ccy, decimals, "STORE_TRANSFER_PENDING_IN",
                    effective_from, recorded_at, order_id=oid, ref_id=transfer_id,
                    pending_delta=a_net,
                    auto_debt_reconcile=False,
                )

            conn.execute(
                """
                UPDATE orders
                SET pending_holder_merchant_id = ?,
                    pending_holder_agent_id = ?
                WHERE order_id = ?
                """,
                (new_merchant_id, new_agent or curr_holder_a, oid),
            )

    conn.execute(
        """
        INSERT INTO store_transfers (
            transfer_id, store_id, old_merchant_id, old_agent_id,
            new_merchant_id, new_agent_id, transfer_mode, effective_from, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            transfer_id,
            store_id,
            old_merch,
            old_agent,
            new_merchant_id,
            new_agent,
            transfer_mode,
            effective_from,
            recorded_at,
        ),
    )

    return 200, {
        "ok": True,
        "transfer_id": transfer_id,
        "store_id": store_id,
        "new_merchant_id": new_merchant_id,
        "transfer_mode": transfer_mode,
    }


def _find_matching_withdrawal_subset(
    candidates: list[sqlite3.Row],
    target_amount: Decimal,
    decimals: int,
) -> list[sqlite3.Row] | None:
    """在同主体、同打款币种的 PENDING 提现单列表中，按申请时间确定性顺序寻找子集使得 sum(payout_amount) == target_amount。"""
    target = quantize_amt(target_amount, decimals)
    n = len(candidates)
    if n == 0:
        return None

    amts = [quantize_amt(to_dec(c["payout_amount"]), decimals) for c in candidates]

    # DFS 确定性优先匹配较早的提现单
    def _dfs(idx: int, current_sum: Decimal, chosen: list[int]) -> list[int] | None:
        if current_sum == target and chosen:
            return chosen
        if idx >= n or current_sum > target:
            return None
        # 剪枝：即便后续全部加上仍小于 target
        rem_max = sum(amts[idx:], Decimal("0"))
        if current_sum + rem_max < target:
            return None

        # 选 idx
        res = _dfs(idx + 1, current_sum + amts[idx], chosen + [idx])
        if res is not None:
            return res
        # 不选 idx
        return _dfs(idx + 1, current_sum, chosen)

    matched_indices = _dfs(0, Decimal("0"), [])
    if matched_indices is None:
        return None
    return [candidates[i] for i in matched_indices]


def _reconcile_matched_withdrawals(
    conn: sqlite3.Connection,
    wd_rows: list[sqlite3.Row],
    bank_txn_id: str,
    paid_at: str,
    recorded_at: str,
) -> list[str]:
    """将匹配成功的 PENDING 提现单结转为 RECONCILED，并将原币本金从 pending_withdrawal 转入 withdrawn_total。"""
    matched_ids: list[str] = []
    for w in wd_rows:
        wid = w["withdrawal_id"]
        entity_id = w["entity_id"]
        ccy = w["currency"]
        amt = to_dec(w["amount"])
        dec = get_currency_decimals(conn, ccy)

        # 原币本金从 settled_balance & pending_withdrawal 中正式划转出账至 withdrawn_total
        # 注意：提现申请 request 时只增加了 pending_withdrawal（锁定 available_balance），未扣减 settled_balance；
        # 因此对账核销完成时：settled_delta = -amt, pending_withdrawal_delta = -amt, withdrawn_delta = +amt
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=dec,
            movement_type="WITHDRAWAL_RECONCILED",
            occurred_at=paid_at,
            recorded_at=recorded_at,
            order_id=None,
            ref_id=bank_txn_id,
            settled_delta=-amt,
            withdrawn_delta=amt,
            pending_withdrawal_delta=-amt,
            auto_debt_reconcile=False,
        )

        conn.execute(
            """
            UPDATE withdrawals
            SET status = 'RECONCILED',
                reconciled_by_txn_id = ?,
                reconciled_at = ?,
                reconciled_recorded_at = ?
            WHERE withdrawal_id = ?
            """,
            (bank_txn_id, paid_at, recorded_at, wid),
        )
        matched_ids.append(wid)
    return matched_ids


def _try_match_single_statement(
    conn: sqlite3.Connection,
    bank_txn_id: str,
    entity_id: str,
    payout_ccy: str,
    total_debit: Decimal,
    req_wids: list[str] | None,
    paid_at: str,
    recorded_at: str,
) -> tuple[str, list[str]]:
    """尝试对单条银行水单进行匹配。返回 (status, matched_withdrawal_ids)。"""
    payout_dec = get_currency_decimals(conn, payout_ccy)

    if req_wids:
        wd_rows: list[sqlite3.Row] = []
        for wid in req_wids:
            w = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
            if not w:
                # 存在尚未到达系统的提现单号：暂存为 UNMATCHED（乱序等待提现单到达）
                return "UNMATCHED", []
            wd_rows.append(w)

        # 检查是否全部处于 PENDING 且币种一致
        for w in wd_rows:
            if w["status"] != "PENDING" or w["payout_currency"] != payout_ccy:
                return "MISMATCH", []

        sum_payout = sum((quantize_amt(to_dec(w["payout_amount"]), payout_dec) for w in wd_rows), Decimal("0"))
        if quantize_amt(sum_payout, payout_dec) == quantize_amt(total_debit, payout_dec):
            matched_ids = _reconcile_matched_withdrawals(conn, wd_rows, bank_txn_id, paid_at, recorded_at)
            return "MATCHED", matched_ids
        else:
            return "MISMATCH", []
    else:
        # 未传 withdrawal_ids：在该主体同打款币种的所有 PENDING 提现单中，按申请时间确定性顺序自动凑单
        candidates = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_at ASC, recorded_at ASC, withdrawal_id ASC
            """,
            (entity_id, payout_ccy),
        ).fetchall()
        subset = _find_matching_withdrawal_subset(candidates, total_debit, payout_dec)
        if subset:
            matched_ids = _reconcile_matched_withdrawals(conn, subset, bank_txn_id, paid_at, recorded_at)
            return "MATCHED", matched_ids
        return "UNMATCHED", []


def try_reconcile_unmatched_statements(
    conn: sqlite3.Connection,
    entity_id: str,
    payout_ccy: str,
    recorded_at: str,
) -> None:
    """当新的提现申请到达时，自动检查是否有此前乱序暂存的 UNMATCHED 银行水单可以完成配平核销。"""
    unmatched_rows = conn.execute(
        """
        SELECT * FROM bank_statements
        WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
        ORDER BY paid_at ASC, recorded_at ASC, rowid ASC
        """,
        (entity_id, payout_ccy),
    ).fetchall()

    for st in unmatched_rows:
        b_id = st["bank_txn_id"]
        tot_debit = to_dec(st["total_debit"])
        req_wids_raw = st["requested_withdrawal_ids_json"]
        req_wids = json.loads(req_wids_raw) if req_wids_raw else None
        status, matched_ids = _try_match_single_statement(
            conn,
            bank_txn_id=b_id,
            entity_id=entity_id,
            payout_ccy=payout_ccy,
            total_debit=tot_debit,
            req_wids=req_wids,
            paid_at=st["paid_at"],
            recorded_at=recorded_at,
        )
        if status != "UNMATCHED":
            conn.execute(
                """
                UPDATE bank_statements
                SET status = ?,
                    matched_withdrawal_ids_json = ?
                WHERE bank_txn_id = ?
                """,
                (status, json.dumps(matched_ids, ensure_ascii=False), b_id),
            )


def request_withdrawal(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#32 发起账户资金提现申请（含穿仓欠款风控拦截、跨币种点差折算与乱序水单自动触发对账）。"""
    withdrawal_id = (payload.get("withdrawal_id") or "").strip()
    entity_id = (payload.get("entity_id") or "").strip()
    amt_raw = payload.get("amount")
    currency = (payload.get("currency") or "EUR").strip().upper()
    payout_ccy = (payload.get("payout_currency") or currency).strip().upper()
    requested_at = payload.get("requested_at") or "2026-01-01T00:00:00Z"
    recorded_at = payload.get("recorded_at") or requested_at

    if not withdrawal_id or not entity_id or amt_raw is None:
        return 400, {"ok": False, "error": "MISSING_WITHDRAWAL_PARAMS"}

    try:
        amt_dec = to_dec(amt_raw)
    except Exception:
        return 400, {"ok": False, "error": "INVALID_AMOUNT"}

    if amt_dec <= Decimal("0"):
        return 400, {"ok": False, "error": "NON_POSITIVE_WITHDRAWAL_AMOUNT"}

    existing = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()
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

    decimals = get_currency_decimals(conn, currency)
    payout_decimals = get_currency_decimals(conn, payout_ccy)
    amt = quantize_amt(amt_dec, decimals)

    # 校验汇率与折算打款金额
    if currency == payout_ccy:
        payout_amt = amt
        fx_used = "1.0000"
        spread_used = 0
    else:
        qt = lookup_fx_quote(conn, currency, payout_ccy, requested_at[:10])
        if not qt:
            return 409, {"ok": False, "error": "FX_RATE_NOT_AVAILABLE", "base": currency, "quote": payout_ccy}
        eff_rate_dec = qt["effective_rate_decimal"]
        payout_amt = quantize_amt(amt * eff_rate_dec, payout_decimals)
        fx_used = qt["rate"]
        spread_used = int(qt["spread_bps"])

    # 风控校验：检查穿仓欠款 debt_balance > 0 或申请金额超出 available_balance
    ensure_account(conn, entity_id, currency)
    acc = conn.execute(
        "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchone()
    sett = to_dec(acc["settled_balance"])
    froz = to_dec(acc["frozen_balance"])
    debt = to_dec(acc["debt_balance"])
    pend_wd = to_dec(acc["pending_withdrawal"])

    if debt > Decimal("0"):
        return 409, {
            "ok": False,
            "error": "OUTSTANDING_DEBT_BLOCKS_WITHDRAWAL",
            "debt_balance": fmt_amt(debt, decimals),
        }

    avail = sett - froz - debt - pend_wd
    if amt > avail:
        return 409, {
            "ok": False,
            "error": "INSUFFICIENT_AVAILABLE_BALANCE",
            "available_balance": fmt_amt(max(Decimal("0"), avail), decimals),
            "requested_amount": fmt_amt(amt, decimals),
        }

    # 冻结提现本金至 pending_withdrawal
    apply_account_movement(
        conn,
        entity_id=entity_id,
        currency=currency,
        decimals=decimals,
        movement_type="WITHDRAWAL_REQUEST",
        occurred_at=requested_at,
        recorded_at=recorded_at,
        order_id=None,
        ref_id=withdrawal_id,
        pending_withdrawal_delta=amt,
        auto_debt_reconcile=False,
    )

    conn.execute(
        """
        INSERT INTO withdrawals (
            withdrawal_id, entity_id, amount, currency, payout_currency,
            payout_amount, fx_rate_used, spread_bps_used, status,
            requested_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
        """,
        (
            withdrawal_id,
            entity_id,
            fmt_amt(amt, decimals),
            currency,
            payout_ccy,
            fmt_amt(payout_amt, payout_decimals),
            fx_used,
            spread_used,
            requested_at,
            recorded_at,
        ),
    )

    # 自动尝试配平此前乱序先到的 UNMATCHED 银行回单
    try_reconcile_unmatched_statements(conn, entity_id, payout_ccy, recorded_at)

    final_w = conn.execute(
        "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
        (withdrawal_id,),
    ).fetchone()

    return 200, {
        "ok": True,
        "withdrawal_id": withdrawal_id,
        "duplicate": False,
        "status": final_w["status"],
        "amount": final_w["amount"],
        "currency": final_w["currency"],
        "payout_currency": final_w["payout_currency"],
        "payout_amount": final_w["payout_amount"],
    }


def reconcile_bank_statements(
    db_manager,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#33 批量导入银行回单核销对账（支持 atomic=true 整批原子回滚、指定单号与无单号子集自动凑单）。"""
    batch_id = (payload.get("batch_id") or "").strip()
    atomic = bool(payload.get("atomic", True))
    recorded_at = payload.get("recorded_at") or "2026-01-01T00:00:00Z"
    statements = payload.get("statements") or []

    if not batch_id:
        return 400, {"ok": False, "error": "MISSING_BATCH_ID"}

    def _validate_stmt(st: dict[str, Any]) -> tuple[bool, str]:
        b_id = (st.get("bank_txn_id") or "").strip()
        ent_id = (st.get("entity_id") or "").strip()
        ccy = (st.get("currency") or "").strip()
        if not b_id or not ent_id or not ccy:
            return False, "MISSING_STATEMENT_FIELDS"
        try:
            paid = to_dec(st.get("paid_amount"))
            fee = to_dec(st.get("bank_fee", "0"))
            if paid <= Decimal("0") or fee < Decimal("0"):
                return False, "NEGATIVE_OR_ZERO_STATEMENT_AMOUNT"
        except Exception:
            return False, "INVALID_STATEMENT_AMOUNT"
        return True, ""

    if atomic:
        # 预先校验所有水单合法性；若在事务内遇到非法数据或故障注入，整个事务自动回滚
        for st in statements:
            ok_s, err_s = _validate_stmt(st)
            if not ok_s:
                return 400, {"ok": False, "error": err_s}

        with db_manager.transaction() as conn:
            results = []
            for idx, st in enumerate(statements):
                if idx > 0:
                    check_stage_fault("FAIL_MID_BATCH")
                b_id = st["bank_txn_id"].strip()
                existing = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id = ?", (b_id,)).fetchone()
                if existing:
                    results.append({
                        "bank_txn_id": b_id,
                        "status": existing["status"],
                        "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
                    })
                    continue

                ent_id = st["entity_id"].strip()
                ccy = st["currency"].strip().upper()
                dec = get_currency_decimals(conn, ccy)
                paid_amt = quantize_amt(st["paid_amount"], dec)
                fee_amt = quantize_amt(st.get("bank_fee", "0"), dec)
                tot_debit = quantize_amt(paid_amt + fee_amt, dec)
                paid_at = st.get("paid_at") or recorded_at
                req_wids = st.get("withdrawal_ids")
                if req_wids is not None and len(req_wids) == 0:
                    req_wids = None

                status, matched_ids = _try_match_single_statement(
                    conn,
                    bank_txn_id=b_id,
                    entity_id=ent_id,
                    payout_ccy=ccy,
                    total_debit=tot_debit,
                    req_wids=req_wids,
                    paid_at=paid_at,
                    recorded_at=recorded_at,
                )

                conn.execute(
                    """
                    INSERT INTO bank_statements (
                        bank_txn_id, batch_id, entity_id, currency,
                        paid_amount, bank_fee, total_debit, paid_at, recorded_at,
                        requested_withdrawal_ids_json, matched_withdrawal_ids_json, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        b_id,
                        batch_id,
                        ent_id,
                        ccy,
                        fmt_amt(paid_amt, dec),
                        fmt_amt(fee_amt, dec),
                        fmt_amt(tot_debit, dec),
                        paid_at,
                        recorded_at,
                        json.dumps(req_wids, ensure_ascii=False) if req_wids is not None else None,
                        json.dumps(matched_ids, ensure_ascii=False),
                        status,
                    ),
                )
                results.append({
                    "bank_txn_id": b_id,
                    "status": status,
                    "matched_withdrawal_ids": matched_ids,
                })

        return 200, {"ok": True, "batch_id": batch_id, "results": results}
    else:
        # atomic = False：逐条独立事务提交，单条非法跳过或标记报错
        results = []
        for st in statements:
            ok_s, err_s = _validate_stmt(st)
            if not ok_s:
                results.append({
                    "bank_txn_id": st.get("bank_txn_id"),
                    "status": "INVALID",
                    "error": err_s,
                    "matched_withdrawal_ids": [],
                })
                continue
            with db_manager.transaction() as conn:
                b_id = st["bank_txn_id"].strip()
                existing = conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id = ?", (b_id,)).fetchone()
                if existing:
                    results.append({
                        "bank_txn_id": b_id,
                        "status": existing["status"],
                        "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
                    })
                    continue

                ent_id = st["entity_id"].strip()
                ccy = st["currency"].strip().upper()
                dec = get_currency_decimals(conn, ccy)
                paid_amt = quantize_amt(st["paid_amount"], dec)
                fee_amt = quantize_amt(st.get("bank_fee", "0"), dec)
                tot_debit = quantize_amt(paid_amt + fee_amt, dec)
                paid_at = st.get("paid_at") or recorded_at
                req_wids = st.get("withdrawal_ids")
                if req_wids is not None and len(req_wids) == 0:
                    req_wids = None

                status, matched_ids = _try_match_single_statement(
                    conn,
                    bank_txn_id=b_id,
                    entity_id=ent_id,
                    payout_ccy=ccy,
                    total_debit=tot_debit,
                    req_wids=req_wids,
                    paid_at=paid_at,
                    recorded_at=recorded_at,
                )

                conn.execute(
                    """
                    INSERT INTO bank_statements (
                        bank_txn_id, batch_id, entity_id, currency,
                        paid_amount, bank_fee, total_debit, paid_at, recorded_at,
                        requested_withdrawal_ids_json, matched_withdrawal_ids_json, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        b_id,
                        batch_id,
                        ent_id,
                        ccy,
                        fmt_amt(paid_amt, dec),
                        fmt_amt(fee_amt, dec),
                        fmt_amt(tot_debit, dec),
                        paid_at,
                        recorded_at,
                        json.dumps(req_wids, ensure_ascii=False) if req_wids is not None else None,
                        json.dumps(matched_ids, ensure_ascii=False),
                        status,
                    ),
                )
                results.append({
                    "bank_txn_id": b_id,
                    "status": status,
                    "matched_withdrawal_ids": matched_ids,
                })

        return 200, {"ok": True, "batch_id": batch_id, "results": results}


def process_bank_return(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#34 银行退汇冲正与退票费入账（BANK_RETURN_FEE 总账分录闭环）。"""
    return_id = (payload.get("return_id") or "").strip()
    withdrawal_id = (payload.get("withdrawal_id") or "").strip()
    fee_raw = payload.get("return_fee", "0")
    reason = payload.get("reason") or "BANK_RETURN"
    returned_at = payload.get("returned_at") or "2026-01-01T00:00:00Z"
    recorded_at = payload.get("recorded_at") or returned_at

    if not return_id or not withdrawal_id:
        return 400, {"ok": False, "error": "MISSING_RETURN_PARAMS"}
    if to_dec(fee_raw) < Decimal("0"):
        return 400, {"ok": False, "error": "NEGATIVE_RETURN_FEE"}

    existing_ret = conn.execute("SELECT * FROM bank_returns WHERE return_id = ?", (return_id,)).fetchone()
    if existing_ret:
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": existing_ret["withdrawal_id"],
            "duplicate": True,
            "status": "RETURNED",
            "return_fee": existing_ret["return_fee"],
        }

    wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
    if not wd:
        return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

    ccy = wd["currency"]
    decimals = get_currency_decimals(conn, ccy)
    return_fee = quantize_amt(fee_raw, decimals)
    amt = to_dec(wd["amount"])
    entity_id = wd["entity_id"]

    if wd["status"] == "RETURNED":
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "duplicate": True,
            "status": "RETURNED",
            "return_fee": wd["return_fee"] or fmt_amt(return_fee, decimals),
        }

    # 1. 将原提现本金退回主体已结算资金池，并按原结算币种扣除银行退汇手续费 return_fee
    if wd["status"] == "PENDING":
        # 原先处于 PENDING：解除 pending_withdrawal 锁定，并从 settled_balance 中扣除 return_fee（若不足自动冲抵/计入 debt_balance）
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            movement_type="BANK_RETURN",
            occurred_at=returned_at,
            recorded_at=recorded_at,
            order_id=None,
            ref_id=return_id,
            settled_delta=-return_fee,
            pending_withdrawal_delta=-amt,
            auto_debt_reconcile=True,
        )
    else:
        # 原先处于 RECONCILED：本金已从 settled_balance 转入 withdrawn_total，现退回 settled_balance 并扣减 withdrawn_total，再扣除 return_fee
        apply_account_movement(
            conn,
            entity_id=entity_id,
            currency=ccy,
            decimals=decimals,
            movement_type="BANK_RETURN",
            occurred_at=returned_at,
            recorded_at=recorded_at,
            order_id=None,
            ref_id=return_id,
            settled_delta=amt - return_fee,
            withdrawn_delta=-amt,
            auto_debt_reconcile=True,
        )

    # 2. 判定 entity_id 的角色（MERCHANT / AGENT / RIDER）并写入 BANK_RETURN_FEE 总账分录
    nodes = get_org_snapshot(conn)
    node = nodes.get(entity_id)
    rider_row = conn.execute("SELECT * FROM riders WHERE rider_id = ?", (entity_id,)).fetchone()

    z = quantize_amt(Decimal("0"), decimals)
    m_delta = z
    a_delta = z
    r_delta = z
    merch_id = None
    agent_id = None
    rider_id = None
    country = "DE"

    if node:
        country = node.get("country") or "DE"
        if node["node_type"] == "MERCHANT":
            merch_id = entity_id
            agent_id = node.get("parent_id")
            m_delta = -return_fee
        elif node["node_type"] == "AGENT":
            agent_id = entity_id
            a_delta = -return_fee
        else:
            merch_id = entity_id
            m_delta = -return_fee
    elif rider_row:
        rider_id = entity_id
        agent_id = rider_row["agent_id"]
        country = rider_row["country"] or "DE"
        r_delta = -return_fee
    else:
        merch_id = entity_id
        m_delta = -return_fee

    append_ledger_entry(
        conn=conn,
        order_id=None,
        ref_id=return_id,
        entry_type="BANK_RETURN_FEE",
        period=period_of(returned_at),
        country=country,
        currency=ccy,
        decimals=decimals,
        store_id=None,
        merchant_id=merch_id,
        agent_id=agent_id,
        rider_id=rider_id,
        merchant_delta=m_delta,
        platform_delta=z,
        agent_delta=a_delta,
        rider_delta=r_delta,
        tax_delta=z,
        customer_cash_delta=-return_fee,
        occurred_at=returned_at,
        recorded_at=recorded_at,
        explanation=f"Bank withdrawal return fee ({reason})",
    )

    conn.execute(
        """
        UPDATE withdrawals
        SET status = 'RETURNED',
            returned_by_id = ?,
            returned_at = ?,
            returned_recorded_at = ?,
            return_fee = ?
        WHERE withdrawal_id = ?
        """,
        (return_id, returned_at, recorded_at, fmt_amt(return_fee, decimals), withdrawal_id),
    )

    conn.execute(
        """
        INSERT INTO bank_returns (
            return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (return_id, withdrawal_id, fmt_amt(return_fee, decimals), reason, returned_at, recorded_at),
    )

    return 200, {
        "ok": True,
        "return_id": return_id,
        "withdrawal_id": withdrawal_id,
        "status": "RETURNED",
        "return_fee": fmt_amt(return_fee, decimals),
    }


def close_accounting_period(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#35 会计期间守恒校验与封账。"""
    country = (payload.get("country") or "").strip()
    period = (payload.get("period") or "").strip()
    closed_at = payload.get("closed_at") or "2026-02-01T00:00:00Z"

    if not country or not period:
        return 400, {"ok": False, "error": "MISSING_PERIOD_CLOSE_PARAMS"}

    existing = conn.execute(
        "SELECT * FROM closed_periods WHERE country = ? AND period = ?",
        (country, period),
    ).fetchone()
    if existing:
        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": int(existing["entry_count"]),
        }

    rows = conn.execute(
        "SELECT * FROM ledger_entries WHERE country = ? AND period = ? ORDER BY seq_id ASC",
        (country, period),
    ).fetchall()

    for r in rows:
        five_sum = (
            to_dec(r["merchant_delta"])
            + to_dec(r["platform_delta"])
            + to_dec(r["agent_delta"])
            + to_dec(r["rider_delta"])
            + to_dec(r["tax_delta"])
        )
        cust_cash = to_dec(r["customer_cash_delta"])
        if five_sum != cust_cash:
            return 409, {
                "ok": False,
                "error": "LEDGER_IMBALANCE_IN_PERIOD",
                "entry_id": r["entry_id"],
            }

    conn.execute(
        """
        INSERT INTO closed_periods (country, period, closed_at, entry_count)
        VALUES (?, ?, ?, ?)
        """,
        (country, period, closed_at, len(rows)),
    )

    return 200, {
        "ok": True,
        "country": country,
        "period": period,
        "closed": True,
        "entry_count": len(rows),
    }


def get_periods_status(
    conn: sqlite3.Connection,
    query: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    """#36 查询国家各会计期间状态。"""
    country = (query.get("country") or "").strip()
    as_of = query.get("as_of")
    if not country:
        return 400, {"ok": False, "error": "MISSING_COUNTRY"}

    if as_of:
        closed_rows = conn.execute(
            "SELECT * FROM closed_periods WHERE country = ? AND closed_at <= ?",
            (country, as_of),
        ).fetchall()
        le_rows = conn.execute(
            """
            SELECT period, COUNT(*) AS cnt
            FROM ledger_entries
            WHERE country = ? AND occurred_at <= ? AND recorded_at <= ?
            GROUP BY period
            """,
            (country, as_of, as_of),
        ).fetchall()
    else:
        closed_rows = conn.execute(
            "SELECT * FROM closed_periods WHERE country = ?",
            (country,),
        ).fetchall()
        le_rows = conn.execute(
            """
            SELECT period, COUNT(*) AS cnt
            FROM ledger_entries
            WHERE country = ?
            GROUP BY period
            """,
            (country,),
        ).fetchall()

    closed_map = {r["period"]: r for r in closed_rows}
    cnt_map = {r["period"]: int(r["cnt"]) for r in le_rows}
    all_periods = sorted(set(closed_map.keys()) | set(cnt_map.keys()))

    periods_list = []
    for p in all_periods:
        c_row = closed_map.get(p)
        periods_list.append({
            "period": p,
            "closed": c_row is not None,
            "closed_at": c_row["closed_at"] if c_row is not None else None,
            "entry_count": cnt_map.get(p, int(c_row["entry_count"]) if c_row is not None else 0),
        })

    return 200, {
        "ok": True,
        "country": country,
        "periods": periods_list,
    }


def recalculate_annual_rebates(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """#37 年度返点与累进佣金跨期追溯重算（自动推导落账至最早未关账期间，支持双模式门店过户归属）。"""
    recalc_id = (payload.get("recalc_id") or "").strip()
    country = (payload.get("country") or "").strip()
    year_val = int(payload.get("year") or 2026)
    recalculated_at = payload.get("recalculated_at") or f"{year_val + 1}-01-05T00:00:00Z"

    if not recalc_id or not country:
        return 400, {"ok": False, "error": "MISSING_RECALC_PARAMS"}

    existing = conn.execute(
        "SELECT * FROM rebate_recalculations WHERE recalc_id = ?",
        (recalc_id,),
    ).fetchone()
    if existing:
        return 200, json.loads(existing["response_json"])

    # 自动推导最早可用未关账期间（从 f"{year_val}-01" 及 recalculated_at 所在月结合未关账表推导）
    # 注意：年度重算通常针对整个 year_val 年度，如果 year_val 年内最早未关账月存在，或顺延至 recalculated_at 起的未关账月
    closed_rows = conn.execute(
        "SELECT period FROM closed_periods WHERE country = ?",
        (country,),
    ).fetchall()
    closed_set = {r["period"] for r in closed_rows}

    # 先寻找该国在该年度最后一个涉及订单的月份或 recalculated_at 的自然月，通过 resolve_open_accounting_period 推导
    ord_rows_all = conn.execute(
        "SELECT * FROM orders WHERE country = ? AND status = 'COMPLETED' ORDER BY completed_at ASC, order_id ASC",
        (country,),
    ).fetchall()
    year_prefix = f"{year_val:04d}-"
    year_orders = [r for r in ord_rows_all if (r["completed_at"] or "").startswith(year_prefix)]

    if year_orders:
        last_ord_period = max(period_of(r["completed_at"]) for r in year_orders)
    else:
        last_ord_period = f"{year_val:04d}-12"

    resolved_period = resolve_open_accounting_period(conn, country, last_ord_period, recalculated_at)

    # 基于截至 recalculated_at 最新已发布的国家规则
    latest_country_rule = find_active_rule(conn, country, recalculated_at, as_of=recalculated_at)
    if not latest_country_rule:
        row_r = conn.execute(
            "SELECT * FROM rules WHERE country = ? AND published_at <= ? ORDER BY published_at DESC, effective_from DESC LIMIT 1",
            (country, recalculated_at),
        ).fetchone()
        if row_r:
            latest_country_rule = {
                "rule_id": row_r["rule_id"],
                "country": row_r["country"],
                "settlement_currency": row_r["settlement_currency"],
                "currency_decimals": int(row_r["currency_decimals"]),
                "commission_tiers": json.loads(row_r["commission_tiers_json"] or "[]"),
                "annual_rebate_tiers": json.loads(row_r["annual_rebate_tiers_json"] or "[]"),
            }

    if not latest_country_rule:
        resp_empty = {
            "ok": True,
            "recalc_id": recalc_id,
            "resolved_period": resolved_period,
            "adjustments": [],
        }
        return 200, resp_empty

    ccy = latest_country_rule["settlement_currency"]
    decimals = int(latest_country_rule["currency_decimals"])
    annual_rebate_tiers = latest_country_rule.get("annual_rebate_tiers") or []

    # 按门店过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）判定每笔订单在年末重算时的归属商家
    # ASSUME_LIABILITIES：年末执行年度返点与佣金追溯重算时，该门店全年订单整体并入 new_merchant_id 名下核算
    # CLEAN_CUTOFF：过户前订单继续归属原发生时商家
    merch_orders_by_period: dict[str, dict[str, list[sqlite3.Row]]] = {}
    merch_all_year_orders: dict[str, list[sqlite3.Row]] = {}
    store_latest_assume_transfer: dict[str, tuple[str, str | None]] = {}

    transfers = conn.execute(
        """
        SELECT * FROM store_transfers
        WHERE effective_from <= ? AND recorded_at <= ?
        ORDER BY effective_from ASC, recorded_at ASC, rowid ASC
        """,
        (recalculated_at, recalculated_at),
    ).fetchall()
    for tr in transfers:
        if (tr["transfer_mode"] or "").upper() == "ASSUME_LIABILITIES":
            store_latest_assume_transfer[tr["store_id"]] = (tr["new_merchant_id"], tr["new_agent_id"])

    for o in year_orders:
        st_id = o["store_id"]
        if st_id in store_latest_assume_transfer:
            eff_m, _ = store_latest_assume_transfer[st_id]
        else:
            eff_m, _ = resolve_liability_attribution_for_order(conn, o, recalculated_at, as_of=recalculated_at)
        if not eff_m:
            continue
        p = period_of(o["completed_at"])
        merch_orders_by_period.setdefault(eff_m, {}).setdefault(p, []).append(o)
        merch_all_year_orders.setdefault(eff_m, []).append(o)

    adjustments: list[dict[str, Any]] = []

    for mid in sorted(merch_all_year_orders.keys()):
        m_year_ords = merch_all_year_orders[mid]
        agent_id, _ = resolve_merchant_agent(conn, mid, at_time=recalculated_at, as_of=recalculated_at)
        if not agent_id and m_year_ords:
            agent_id = m_year_ords[-1]["agent_id_occ"]

        # 1. 重算该商家该年度各月在最新规则/专属协议下的超额累进应缴佣金
        expected_year_plat_comm = Decimal("0")
        expected_year_agent_comm = Decimal("0")
        annual_net_gmv = Decimal("0")

        for p, p_ords in sorted(merch_orders_by_period.get(mid, {}).items()):
            # 获取截至 recalculated_at 对该商家生效的最新规则或协议
            p_time = p_ords[-1]["completed_at"] or f"{p}-15T00:00:00Z"
            eff_rule = resolve_effective_rule_for_order(conn, country, None, mid, p_time, as_of=recalculated_at)
            # 若存在更新的全局国家规则，但无商家专属协议，则采用 latest_country_rule 的阶梯
            if not eff_rule.get("contract_id"):
                tiers = latest_country_rule.get("commission_tiers") or []
            else:
                tiers = eff_rule.get("commission_tiers") or []

            month_gmv = Decimal("0")
            for o in p_ords:
                cb = o["commission_base_excl_tax"]
                g_val = to_dec(cb) if (cb and to_dec(cb) > 0) else to_dec(o["settled_goods_excl_tax"])
                month_gmv += g_val
                annual_net_gmv += g_val

            p_comm, a_comm = compute_progressive_commission(tiers, Decimal("0"), month_gmv, decimals)
            expected_year_plat_comm += p_comm
            expected_year_agent_comm += a_comm

        # 2. 计算该商家这些订单在账本中实际已扣除的平台与代理商品佣金 + 历史已入账的 ADJUSTMENT
        actual_year_plat_comm = Decimal("0")
        actual_year_agent_comm = Decimal("0")

        for o in m_year_ords:
            oid = o["order_id"]
            cur_sp = json.loads(o["net_splits_json"] or "{}")
            deliv_pricing = json.loads(o["delivery_pricing_json"] or "{}")
            fx_r = to_dec(o["fx_rate"], "1")
            init_sp = json.loads((o["initial_splits_json"] if "initial_splits_json" in o.keys() else "{}") or "{}") or cur_sp
            init_cust_deliv = quantize_amt(to_dec(deliv_pricing.get("customer_delivery_fee"), "0") * fx_r, decimals)
            init_rider_net = to_dec(init_sp.get("rider_net"), "0")
            init_deliv_margin = init_cust_deliv - init_rider_net

            le_ord = conn.execute(
                "SELECT * FROM ledger_entries WHERE order_id = ? ORDER BY seq_id ASC",
                (oid,),
            ).fetchall()
            non_comm_plat = init_deliv_margin - to_dec(o["platform_coupon_subsidy"] or "0")
            non_comm_agent = -to_dec(o["agent_coupon_subsidy"] or "0")

            for le in le_ord:
                et = le["entry_type"]
                if et in ("DELIVERY_ADJUSTMENT", "DISPUTE_PENALTY"):
                    non_comm_plat += to_dec(le["platform_delta"])
                    non_comm_agent += to_dec(le["agent_delta"])
                elif et == "REFUND":
                    ref_row = conn.execute("SELECT * FROM order_refunds WHERE refund_id = ?", (le["ref_id"],)).fetchone()
                    if ref_row and ref_row["reason"] == "GOODWILL":
                        non_comm_plat += to_dec(le["platform_delta"])
                    elif ref_row and ref_row["reason"] == "ORDER_ABORTED":
                        deliv_ref = to_dec(ref_row["refund_delivery_amount"] or "0")
                        if init_cust_deliv > 0 and deliv_ref > 0:
                            d_ratio = min(Decimal("1"), deliv_ref / init_cust_deliv)
                            non_comm_plat -= quantize_amt(init_deliv_margin * d_ratio, decimals)

            ord_plat_comm = to_dec(cur_sp.get("platform_net"), "0") - non_comm_plat
            ord_agent_comm = to_dec(cur_sp.get("agent_net"), "0") - non_comm_agent
            actual_year_plat_comm += ord_plat_comm
            actual_year_agent_comm += ord_agent_comm

        # 查找归属于该商家（或 ASSUME_LIABILITIES 合并进来）的历次 ADJUSTMENT 分录
        involved_merchants = {mid} | {o["merchant_id_occ"] for o in m_year_ords if o["merchant_id_occ"]}
        for inv_m in involved_merchants:
            adj_rows = conn.execute(
                """
                SELECT * FROM ledger_entries
                WHERE merchant_id = ? AND country = ? AND currency = ? AND entry_type = 'ADJUSTMENT'
                """,
                (inv_m, country, ccy),
            ).fetchall()
            for ar in adj_rows:
                # 仅计入属于该年度的月度调整或该年度重算调整
                nat_p = ar["natural_period"] or ar["period"]
                meta = json.loads((ar["meta_json"] if "meta_json" in ar.keys() else "{}") or "{}")
                if nat_p.startswith(year_prefix) or meta.get("recalc_year") == year_val:
                    actual_year_plat_comm += to_dec(ar["platform_delta"])
                    actual_year_agent_comm += to_dec(ar["agent_delta"])

        # 3. 计算全年达标返点（取满足 min_annual_gmv <= annual_net_gmv 的最高一档 rebate_rate，由平台返还商家）
        matched_rebate_rate = Decimal("0")
        for rt in annual_rebate_tiers:
            min_ann = to_dec(rt.get("min_annual_gmv"), "0")
            r_rate = to_dec(rt.get("rebate_rate"), "0")
            if annual_net_gmv >= min_ann and r_rate >= matched_rebate_rate:
                matched_rebate_rate = r_rate

        annual_rebate_amt = quantize_amt(annual_net_gmv * matched_rebate_rate, decimals)

        # 平台目标总净收 = expected_year_plat_comm - annual_rebate_amt
        target_plat_total = quantize_amt(expected_year_plat_comm - annual_rebate_amt, decimals)
        target_agent_total = quantize_amt(expected_year_agent_comm, decimals)

        delta_plat = quantize_amt(target_plat_total - actual_year_plat_comm, decimals)
        delta_agent = quantize_amt(target_agent_total - actual_year_agent_comm, decimals)
        delta_merch = quantize_amt(-(delta_plat + delta_agent), decimals)
        z = quantize_amt(Decimal("0"), decimals)

        if delta_plat != 0 or delta_agent != 0 or delta_merch != 0:
            le_created = append_ledger_entry(
                conn=conn,
                order_id=None,
                ref_id=recalc_id,
                entry_type="ADJUSTMENT",
                period=resolved_period,
                country=country,
                currency=ccy,
                decimals=decimals,
                store_id=None,
                merchant_id=mid,
                agent_id=agent_id,
                rider_id=None,
                merchant_delta=delta_merch,
                platform_delta=delta_plat,
                agent_delta=delta_agent,
                rider_delta=z,
                tax_delta=z,
                customer_cash_delta=z,
                occurred_at=recalculated_at,
                recorded_at=recalculated_at,
                explanation=f"Annual rebate and progressive commission recalculation ({year_val})",
                meta={"recalc_year": year_val, "recalc_id": recalc_id},
            )
            resolved_period = le_created["period"]

            apply_account_movement(
                conn, mid, ccy, decimals, "ANNUAL_REBATE_ADJUSTMENT",
                recalculated_at, recalculated_at, order_id=None, ref_id=recalc_id,
                settled_delta=delta_merch,
                auto_debt_reconcile=True,
            )
            if agent_id and delta_agent != 0:
                apply_account_movement(
                    conn, agent_id, ccy, decimals, "ANNUAL_REBATE_ADJUSTMENT",
                    recalculated_at, recalculated_at, order_id=None, ref_id=recalc_id,
                    settled_delta=delta_agent,
                    auto_debt_reconcile=True,
                )
            if delta_plat != 0:
                apply_account_movement(
                    conn, "HQ", ccy, decimals, "ANNUAL_REBATE_ADJUSTMENT",
                    recalculated_at, recalculated_at, order_id=None, ref_id=recalc_id,
                    settled_delta=delta_plat,
                    auto_debt_reconcile=False,
                )

            adjustments.append({
                "merchant_id": mid,
                "currency": ccy,
                "delta_merchant_net": fmt_amt(delta_merch, decimals),
                "delta_platform_net": fmt_amt(delta_plat, decimals),
                "delta_agent_net": fmt_amt(delta_agent, decimals),
            })

    resp = {
        "ok": True,
        "recalc_id": recalc_id,
        "resolved_period": resolved_period,
        "adjustments": adjustments,
    }
    conn.execute(
        """
        INSERT INTO rebate_recalculations (
            recalc_id, country, year, recalculated_at, resolved_period, response_json
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            recalc_id,
            country,
            year_val,
            recalculated_at,
            resolved_period,
            json.dumps(resp, ensure_ascii=False),
        ),
    )
    return 200, resp


def export_audit_snapshot(
    app,
    conn: sqlite3.Connection,
    as_of: str | None = None,
) -> dict[str, Any]:
    """#38 总部全量双时间线审计快照导出。"""
    # 1. Orders
    if as_of:
        ord_rows = conn.execute(
            """
            SELECT * FROM orders
            WHERE (ordered_at IS NULL OR ordered_at <= ?)
              AND (created_recorded_at IS NULL OR created_recorded_at <= ?)
            ORDER BY order_id ASC
            """,
            (as_of, as_of),
        ).fetchall()
    else:
        ord_rows = conn.execute("SELECT * FROM orders ORDER BY order_id ASC").fetchall()

    orders_list = []
    pending_ooo = []
    for o in ord_rows:
        st = o["status"]
        fs = o["funds_stage"]
        if as_of:
            if st == "COMPLETED" and ((o["completed_at"] and o["completed_at"] > as_of) or (o["completed_recorded_at"] and o["completed_recorded_at"] > as_of)):
                st = "CREATED"
                fs = "NONE"
            elif st == "CANCELLED" and ((o["cancelled_at"] and o["cancelled_at"] > as_of) or (o["cancelled_recorded_at"] and o["cancelled_recorded_at"] > as_of)):
                st = "CREATED"
                fs = "NONE"
            if fs == "RELEASED" and ((o["released_at"] and o["released_at"] > as_of) or (o["released_recorded_at"] and o["released_recorded_at"] > as_of)):
                fs = "PENDING"

        if st == "PENDING_CREATE":
            pending_ooo.append({"type": "ORDER_EVENT", "order_id": o["order_id"], "status": st})
        else:
            orders_list.append({
                "order_id": o["order_id"],
                "country": o["country"],
                "store_id": o["store_id"],
                "status": st,
                "funds_stage": fs,
                "settlement_currency": o["settlement_currency"] or o["order_currency"],
            })

    # 2. Ledger entries
    if as_of:
        le_rows = conn.execute(
            """
            SELECT * FROM ledger_entries
            WHERE occurred_at <= ? AND recorded_at <= ?
            ORDER BY seq_id ASC
            """,
            (as_of, as_of),
        ).fetchall()
    else:
        le_rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq_id ASC").fetchall()

    ledger_list = []
    for r in le_rows:
        ledger_list.append({
            "entry_id": r["entry_id"],
            "order_id": r["order_id"],
            "entry_type": r["entry_type"],
            "country": r["country"],
            "period": r["period"],
            "currency": r["currency"],
            "merchant_id": r["merchant_id"],
            "agent_id": r["agent_id"],
            "rider_id": r["rider_id"],
            "merchant_delta": r["merchant_delta"],
            "platform_delta": r["platform_delta"],
            "agent_delta": r["agent_delta"],
            "rider_delta": r["rider_delta"],
            "tax_delta": r["tax_delta"],
            "customer_cash_delta": r["customer_cash_delta"],
            "occurred_at": r["occurred_at"],
            "recorded_at": r["recorded_at"],
        })

    # 3. Accounts
    acc_pairs = conn.execute("SELECT entity_id, currency FROM accounts ORDER BY entity_id ASC, currency ASC").fetchall()
    accounts_list = []
    for ap in acc_pairs:
        _, b_data = app.get_account_balance(ap["entity_id"], {"currency": ap["currency"], **({"as_of": as_of} if as_of else {})})
        accounts_list.append({
            "entity_id": ap["entity_id"],
            "currency": ap["currency"],
            "pending_balance": b_data["pending_balance"],
            "settled_balance": b_data["settled_balance"],
            "frozen_balance": b_data["frozen_balance"],
            "debt_balance": b_data["debt_balance"],
            "withdrawn_total": b_data["withdrawn_total"],
            "pending_withdrawal": b_data["pending_withdrawal"],
            "available_balance": b_data["available_balance"],
        })

    # 4. Campaigns
    camp_rows = conn.execute("SELECT campaign_id FROM campaigns ORDER BY campaign_id ASC").fetchall()
    campaigns_list = []
    for cr in camp_rows:
        st_c, c_data = app.get_campaign(cr["campaign_id"], {"as_of": as_of} if as_of else {})
        if st_c == 200:
            campaigns_list.append({
                "campaign_id": c_data["campaign_id"],
                "currency": c_data["currency"],
                "budget_cap": c_data["budget_cap"],
                "budget_used": c_data["budget_used"],
                "budget_remaining": c_data["budget_remaining"],
            })

    # 5. Closed periods
    if as_of:
        cp_rows = conn.execute(
            "SELECT * FROM closed_periods WHERE closed_at <= ? ORDER BY country ASC, period ASC",
            (as_of,),
        ).fetchall()
    else:
        cp_rows = conn.execute("SELECT * FROM closed_periods ORDER BY country ASC, period ASC").fetchall()
    closed_periods_list = [
        {"country": r["country"], "period": r["period"], "closed_at": r["closed_at"]}
        for r in cp_rows
    ]

    # 6. Withdrawals
    if as_of:
        wd_rows = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE requested_at <= ? AND recorded_at <= ?
            ORDER BY withdrawal_id ASC
            """,
            (as_of, as_of),
        ).fetchall()
    else:
        wd_rows = conn.execute("SELECT * FROM withdrawals ORDER BY withdrawal_id ASC").fetchall()

    withdrawals_list = []
    for w in wd_rows:
        w_st = w["status"]
        if as_of:
            if w_st == "RETURNED" and ((w["returned_at"] and w["returned_at"] > as_of) or (w["returned_recorded_at"] and w["returned_recorded_at"] > as_of)):
                w_st = "RECONCILED" if w["reconciled_at"] and w["reconciled_at"] <= as_of else "PENDING"
            if w_st == "RECONCILED" and ((w["reconciled_at"] and w["reconciled_at"] > as_of) or (w["reconciled_recorded_at"] and w["reconciled_recorded_at"] > as_of)):
                w_st = "PENDING"
        withdrawals_list.append({
            "withdrawal_id": w["withdrawal_id"],
            "entity_id": w["entity_id"],
            "amount": w["amount"],
            "currency": w["currency"],
            "payout_currency": w["payout_currency"],
            "payout_amount": w["payout_amount"],
            "status": w_st,
        })

    # 7. Bank statements
    if as_of:
        bs_rows = conn.execute(
            """
            SELECT * FROM bank_statements
            WHERE paid_at <= ? AND recorded_at <= ?
            ORDER BY bank_txn_id ASC
            """,
            (as_of, as_of),
        ).fetchall()
    else:
        bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY bank_txn_id ASC").fetchall()

    bank_statements_list = []
    for b in bs_rows:
        bank_statements_list.append({
            "bank_txn_id": b["bank_txn_id"],
            "entity_id": b["entity_id"],
            "currency": b["currency"],
            "paid_amount": b["paid_amount"],
            "bank_fee": b["bank_fee"],
            "status": b["status"],
        })
        if b["status"] == "UNMATCHED":
            pending_ooo.append({"type": "BANK_STATEMENT", "bank_txn_id": b["bank_txn_id"], "status": "UNMATCHED"})

    # 8. Pending refunds out-of-order
    p_refs = conn.execute("SELECT refund_id, order_id FROM order_refunds WHERE status = 'PENDING_ORDER'").fetchall()
    for pr in p_refs:
        pending_ooo.append({"type": "ORDER_REFUND", "refund_id": pr["refund_id"], "order_id": pr["order_id"], "status": "PENDING_ORDER"})

    return {
        "ok": True,
        "as_of": as_of,
        "orders": orders_list,
        "ledger_entries": ledger_list,
        "accounts": accounts_list,
        "campaigns": campaigns_list,
        "closed_periods": closed_periods_list,
        "withdrawals": withdrawals_list,
        "bank_statements": bank_statements_list,
        "pending_out_of_order": pending_ooo,
    }
