# -*- coding: utf-8 -*-
"""第 3 轮终局业务模块（#29–#38）：汇率点差、双模式门店过户、提现与银行对账、退汇、封账、年度返点重算与审计快照。"""
from __future__ import annotations

from contextlib import closing
from decimal import Decimal
import json
import sqlite3
from typing import Any

from db import check_stage_fault, get_actor_id
from domain import (
    get_currency_decimals,
    get_entity_pool_state,
    get_org_snapshot,
    get_rider,
    is_period_closed,
    lookup_fx_rate,
    progressive_fee_cumulative,
    resolve_contract_override,
    resolve_open_period,
    resolve_store_attribution,
)
from money import (
    ONE,
    ZERO,
    ValidationError,
    fmt,
    fmt_rate,
    norm_iso,
    now_iso,
    period_of,
    quantize,
    raw_iso,
    to_dec,
)

_VALID_TRANSFER_MODES = {"CLEAN_CUTOFF", "ASSUME_LIABILITIES"}


def _subset_match_withdrawals(
    pending_rows: list[sqlite3.Row],
    target_minor: int,
    decimals: int,
) -> list[sqlite3.Row] | None:
    """按确定性申请顺序在 PENDING 提现单中寻找 payout_amount 严格等于 target 的子集。"""
    if target_minor <= 0 or not pending_rows:
        return None
    scale = 10 ** max(0, decimals)
    items: list[tuple[int, sqlite3.Row]] = []
    for r in pending_rows:
        val = int((to_dec(r["payout_amount"]) * scale).to_integral_value())
        if val <= target_minor:
            items.append((val, r))

    # 快速通道：单笔精确命中
    for val, r in items:
        if val == target_minor:
            return [r]

    # 快速通道：全部合计命中
    if sum(v for v, _ in items) == target_minor:
        return [r for _, r in items]

    # 回溯搜索（剪枝 + 确定性顺序，限制步数防止极端组合爆炸）
    n = len(items)
    suffix_sum = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sum[i] = suffix_sum[i + 1] + items[i][0]

    steps = [0]
    max_steps = 50000
    chosen: list[sqlite3.Row] = []

    def dfs(idx: int, rem: int) -> bool:
        if rem == 0:
            return True
        if idx >= n or rem < 0 or rem > suffix_sum[idx]:
            return False
        steps[0] += 1
        if steps[0] > max_steps:
            return False
        val, r = items[idx]
        if val <= rem:
            chosen.append(r)
            if dfs(idx + 1, rem - val):
                return True
            chosen.pop()
        return dfs(idx + 1, rem)

    if dfs(0, target_minor):
        return list(chosen)
    return None


class SettlementRound3Mixin:
    """混入 SettlementService，提供第 3 轮最后 10 个全球资金清结算与封账接口。"""

    # -------------------- #29 维护汇率牌价与换汇点差 --------------------
    def upsert_fx_rate(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            base = str(payload.get("base_currency") or "").strip().upper()
            quote = str(payload.get("quote_currency") or "").strip().upper()
            rate = to_dec(payload.get("rate"), "rate")
            spread_bps = int(payload.get("spread_bps", 0))
            eff_date = str(payload.get("effective_date") or "").strip()[:10]
            rec_raw = raw_iso(payload.get("recorded_at"), f"{eff_date}T00:00:00Z" if eff_date else now_iso())
            rec_norm = norm_iso(rec_raw)
            if not base or not quote or not eff_date or rate <= ZERO or spread_bps < 0 or spread_bps >= 10000:
                return 400, {"ok": False, "error": "INVALID_FX_RATE_PAYLOAD"}
        except (ValidationError, ValueError, TypeError) as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO fx_rates(base_currency, quote_currency, rate, spread_bps, effective_date, recorded_at, recorded_at_raw)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(base_currency, quote_currency, effective_date, recorded_at) DO UPDATE SET
                    rate = excluded.rate,
                    spread_bps = excluded.spread_bps
                """,
                (base, quote, fmt_rate(rate), spread_bps, eff_date, rec_norm, rec_raw),
            )
            return 200, {"ok": True, "base_currency": base, "quote_currency": quote, "effective_date": eff_date}

    # -------------------- #30 查询汇率与折后提现牌价 --------------------
    def get_fx_quote(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        base = (query.get("base") or "").strip().upper()
        quote = (query.get("quote") or "").strip().upper()
        date_str = (query.get("date") or "").strip()[:10] or now_iso()[:10]
        if not base or not quote:
            return 400, {"ok": False, "error": "MISSING_BASE_OR_QUOTE"}
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            fx = lookup_fx_rate(conn, base, quote, date_str, as_of=as_of_norm)
            if fx is None:
                return 404, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            return 200, {
                "ok": True,
                "base_currency": fx["base_currency"],
                "quote_currency": fx["quote_currency"],
                "effective_date": fx["effective_date"],
                "rate": fmt_rate(fx["rate"], min_decimals=4),
                "spread_bps": fx["spread_bps"],
                "effective_rate_after_spread": fmt_rate(fx["effective_rate_after_spread"], min_decimals=4),
            }

    # -------------------- #31 门店所有权并购过户 --------------------
    def transfer_store(self, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            transfer_id = str(payload.get("transfer_id") or "").strip()
            new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
            mode = str(payload.get("transfer_mode") or "").strip().upper()
            eff_raw = raw_iso(payload.get("effective_from"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), eff_raw)
            eff_norm = norm_iso(eff_raw)
            rec_norm = norm_iso(rec_raw)
            if not transfer_id or not store_id or not new_merchant_id or mode not in _VALID_TRANSFER_MODES:
                return 400, {"ok": False, "error": "INVALID_TRANSFER_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
                (transfer_id,),
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "transfer_id": transfer_id,
                    "store_id": existing["store_id"],
                    "new_merchant_id": existing["new_merchant_id"],
                    "transfer_mode": existing["transfer_mode"],
                    "duplicate": True,
                }

            old_merch, old_agent = resolve_store_attribution(conn, store_id, at=eff_norm)
            nodes = get_org_snapshot(conn, at=eff_norm)
            new_m_node = nodes.get(new_merchant_id)
            new_agent_id = (new_m_node.get("parent_id") if new_m_node else None) or old_agent or ""
            store_country = (
                (nodes.get(store_id) or {}).get("country")
                or (new_m_node or {}).get("country")
                or ""
            )

            # 记录过户主表
            conn.execute(
                """
                INSERT INTO store_transfers(
                    transfer_id, store_id, old_merchant_id, old_agent_id,
                    new_merchant_id, new_agent_id, transfer_mode,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transfer_id, store_id, old_merch, old_agent,
                    new_merchant_id, new_agent_id, mode,
                    eff_norm, eff_raw, rec_norm, rec_raw,
                ),
            )

            # 写入 org_events，自 effective_from 起门店组织树归属切换至新商家
            conn.execute(
                """
                INSERT OR IGNORE INTO org_events(
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, effective_from_raw, recorded_at, recorded_at_raw, metadata_json
                ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"TRF_ORG_{transfer_id}", store_id, new_merchant_id, store_country or None,
                    eff_norm, eff_raw, rec_norm, rec_raw,
                    json.dumps({"transfer_id": transfer_id, "transfer_mode": mode}, ensure_ascii=False),
                ),
            )

            # 承债整体收购模式：将尚未释放的历史 PENDING 在途订单担保款转移至新商家（及其新代理）
            if mode == "ASSUME_LIABILITIES":
                pending_orders = conn.execute(
                    """
                    SELECT order_id, country, period FROM orders
                    WHERE store_id = ? AND funds_stage = 'PENDING' AND ordered_at < ?
                    """,
                    (store_id, eff_norm),
                ).fetchall()
                for po in pending_orders:
                    conn.execute(
                        """
                        UPDATE orders SET beneficiary_merchant_id = ?, beneficiary_agent_id = ?
                        WHERE order_id = ?
                        """,
                        (new_merchant_id, new_agent_id, po["order_id"]),
                    )
                    # 若所属期间未封账，直接将 PENDING 账本行的在途归属更新为新商家
                    if not (po["period"] and is_period_closed(conn, po["country"], po["period"])):
                        conn.execute(
                            """
                            UPDATE ledger_entries SET merchant_id = ?, agent_id = ?
                            WHERE order_id = ? AND funds_pool = 'PENDING'
                            """,
                            (new_merchant_id, new_agent_id, po["order_id"]),
                        )

            return 200, {
                "ok": True,
                "transfer_id": transfer_id,
                "store_id": store_id,
                "new_merchant_id": new_merchant_id,
                "transfer_mode": mode,
            }

    # -------------------- #32 发起账户资金提现申请 --------------------
    def request_withdrawal(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
            entity_id = str(payload.get("entity_id") or "").strip()
            amount = to_dec(payload.get("amount"), "amount")
            currency = str(payload.get("currency") or "").strip().upper()
            payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
            req_raw = raw_iso(payload.get("requested_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), req_raw)
            req_norm = norm_iso(req_raw)
            rec_norm = norm_iso(rec_raw)
            if not withdrawal_id or not entity_id or not currency or amount <= ZERO:
                return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
            if existing is not None:
                dec = get_currency_decimals(conn, existing["currency"])
                pdec = get_currency_decimals(conn, existing["payout_currency"])
                return 200, {
                    "ok": True,
                    "withdrawal_id": withdrawal_id,
                    "duplicate": True,
                    "status": existing["status"],
                    "amount": fmt(existing["amount"], dec),
                    "currency": existing["currency"],
                    "payout_currency": existing["payout_currency"],
                    "payout_amount": fmt(existing["payout_amount"], pdec),
                }

            dec = get_currency_decimals(conn, currency)
            pdec = get_currency_decimals(conn, payout_currency)
            amt_q = quantize(amount, dec)

            nodes = get_org_snapshot(conn, at=req_norm)
            if entity_id in nodes:
                etype = nodes[entity_id]["node_type"]
            else:
                etype = "RIDER"

            # BEGIN IMMEDIATE 串行校验欠款与可用余额，严防高并发超提
            pool = get_entity_pool_state(conn, entity_id, etype, currency)
            if pool["debt_balance"] > ZERO:
                return 409, {"ok": False, "error": "OUTSTANDING_DEBT", "debt_balance": fmt(pool["debt_balance"], dec)}
            if amt_q > pool["available_balance"]:
                return 409, {
                    "ok": False,
                    "error": "INSUFFICIENT_AVAILABLE_BALANCE",
                    "available_balance": fmt(pool["available_balance"], dec),
                }

            if payout_currency != currency:
                fx = lookup_fx_rate(conn, currency, payout_currency, req_raw[:10])
                if fx is None:
                    return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND", "base": currency, "quote": payout_currency}
                eff_rate = fx["effective_rate_after_spread"]
                spread_bps = fx["spread_bps"]
                payout_amt = quantize(amt_q * eff_rate, pdec)
            else:
                eff_rate = ONE
                spread_bps = 0
                payout_amt = amt_q

            check_stage_fault("FAIL_MID_SETTLEMENT")

            conn.execute(
                """
                INSERT INTO withdrawals(
                    withdrawal_id, entity_id, entity_type, amount, currency,
                    payout_currency, payout_amount, fx_rate_used, spread_bps_used,
                    status, requested_at, requested_at_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
                """,
                (
                    withdrawal_id, entity_id, etype, fmt(amt_q, dec), currency,
                    payout_currency, fmt(payout_amt, pdec), fmt_rate(eff_rate, min_decimals=4), spread_bps,
                    req_norm, req_raw, rec_norm, rec_raw,
                ),
            )

            # 尝试匹配此前乱序先到的 UNMATCHED 银行回单
            self._retry_unmatched_statements(conn, entity_id, payout_currency, rec_norm)

            final_status = conn.execute(
                "SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
            ).fetchone()["status"]
            return 200, {
                "ok": True,
                "withdrawal_id": withdrawal_id,
                "duplicate": False,
                "status": final_status,
                "amount": fmt(amt_q, dec),
                "currency": currency,
                "payout_currency": payout_currency,
                "payout_amount": fmt(payout_amt, pdec),
            }

    def _try_match_statement(
        self,
        conn: sqlite3.Connection,
        bank_txn_id: str,
        entity_id: str,
        currency: str,
        paid_amount: Decimal,
        bank_fee: Decimal,
        requested_wids: list[str],
        rec_norm: str,
    ) -> tuple[str, list[str]]:
        dec = get_currency_decimals(conn, currency)
        target = quantize(paid_amount + bank_fee, dec)

        if requested_wids:
            rows = []
            for wid in requested_wids:
                wr = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                if wr is None:
                    # 尚有提现单未到达 -> 乱序暂存
                    return "UNMATCHED", []
                rows.append(wr)
            if any(r["status"] != "PENDING" for r in rows):
                return "MISMATCH", []
            total_payout = sum((to_dec(r["payout_amount"]) for r in rows), ZERO)
            if quantize(total_payout, dec) == target:
                for r in rows:
                    conn.execute(
                        "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                        (rec_norm, r["withdrawal_id"]),
                    )
                return "MATCHED", [r["withdrawal_id"] for r in rows]
            return "MISMATCH", []
        else:
            pending_rows = conn.execute(
                """
                SELECT * FROM withdrawals
                WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
                ORDER BY requested_at ASC, rowid ASC
                """,
                (entity_id, currency),
            ).fetchall()
            scale = 10 ** max(0, dec)
            target_minor = int((target * scale).to_integral_value())
            matched = _subset_match_withdrawals(pending_rows, target_minor, dec)
            if matched:
                mids = [r["withdrawal_id"] for r in matched]
                for wid in mids:
                    conn.execute(
                        "UPDATE withdrawals SET status = 'RECONCILED', reconciled_at = ? WHERE withdrawal_id = ?",
                        (rec_norm, wid),
                    )
                return "MATCHED", mids
            return "UNMATCHED", []

    def _retry_unmatched_statements(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        payout_currency: str,
        rec_norm: str,
    ) -> None:
        unmatched = conn.execute(
            """
            SELECT * FROM bank_statements
            WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
            ORDER BY paid_at ASC, rowid ASC
            """,
            (entity_id, payout_currency),
        ).fetchall()
        for s in unmatched:
            req_wids = json.loads(s["requested_withdrawal_ids_json"] or "[]")
            status, matched = self._try_match_statement(
                conn,
                s["bank_txn_id"],
                s["entity_id"],
                s["currency"],
                to_dec(s["paid_amount"]),
                to_dec(s["bank_fee"]),
                req_wids,
                rec_norm,
            )
            if status != "UNMATCHED":
                conn.execute(
                    "UPDATE bank_statements SET status = ?, matched_withdrawal_ids_json = ? WHERE bank_txn_id = ?",
                    (status, json.dumps(matched, ensure_ascii=False), s["bank_txn_id"]),
                )

    # -------------------- #33 批量导入银行回单核销对账 --------------------
    def import_bank_statements(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            batch_id = str(payload.get("batch_id") or "").strip() or f"BAT_{now_iso()}"
            atomic = bool(payload.get("atomic", True))
            rec_raw = raw_iso(payload.get("recorded_at"), now_iso())
            rec_norm = norm_iso(rec_raw)
            statements = payload.get("statements")
            if not isinstance(statements, list):
                return 400, {"ok": False, "error": "INVALID_STATEMENTS_LIST"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        def process_one(conn: sqlite3.Connection, stmt: dict[str, Any]) -> dict[str, Any]:
            btx = str(stmt.get("bank_txn_id") or "").strip()
            entity_id = str(stmt.get("entity_id") or "").strip()
            currency = str(stmt.get("currency") or "").strip().upper()
            paid_amt = to_dec(stmt.get("paid_amount"), "paid_amount")
            bank_fee = to_dec(stmt.get("bank_fee", "0"), allow_none=True)
            paid_raw = raw_iso(stmt.get("paid_at"), rec_raw)
            paid_norm = norm_iso(paid_raw)
            wids_in = stmt.get("withdrawal_ids")
            req_wids = [str(w).strip() for w in wids_in if str(w).strip()] if isinstance(wids_in, list) else []
            if not btx or not entity_id or not currency or paid_amt < ZERO or bank_fee < ZERO:
                raise ValidationError(f"非法银行回单: {btx}")

            existing = conn.execute(
                "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?", (btx,)
            ).fetchone()
            if existing is not None:
                return {
                    "bank_txn_id": btx,
                    "status": existing["status"],
                    "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
                    "duplicate": True,
                }

            dec = get_currency_decimals(conn, currency)
            paid_q = quantize(paid_amt, dec)
            fee_q = quantize(bank_fee, dec)
            status, matched = self._try_match_statement(
                conn, btx, entity_id, currency, paid_q, fee_q, req_wids, rec_norm
            )
            conn.execute(
                """
                INSERT INTO bank_statements(
                    bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee,
                    paid_at, paid_at_raw, requested_withdrawal_ids_json, matched_withdrawal_ids_json,
                    status, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    btx, batch_id, entity_id, currency, fmt(paid_q, dec), fmt(fee_q, dec),
                    paid_norm, paid_raw,
                    json.dumps(req_wids, ensure_ascii=False),
                    json.dumps(matched, ensure_ascii=False),
                    status, rec_norm, rec_raw,
                ),
            )
            return {"bank_txn_id": btx, "status": status, "matched_withdrawal_ids": matched}

        if atomic:
            try:
                with self.db.transaction(immediate=True) as conn:
                    results = []
                    for stmt in statements:
                        results.append(process_one(conn, stmt))
                    check_stage_fault("FAIL_MID_SETTLEMENT")
                return 200, {"ok": True, "batch_id": batch_id, "results": results}
            except ValidationError as e:
                return 400, {"ok": False, "error": "INVALID_STATEMENT", "detail": str(e)}
        else:
            results = []
            for stmt in statements:
                try:
                    with self.db.transaction(immediate=True) as conn:
                        results.append(process_one(conn, stmt))
                except ValidationError as e:
                    results.append({"bank_txn_id": str(stmt.get("bank_txn_id") or ""), "status": "ERROR", "error": str(e)})
            return 200, {"ok": True, "batch_id": batch_id, "results": results}

    # -------------------- #34 银行退汇冲正与退票费入账 --------------------
    def bank_return(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            return_id = str(payload.get("return_id") or "").strip()
            withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
            return_fee = to_dec(payload.get("return_fee", "0"), allow_none=True)
            reason = str(payload.get("reason") or "")
            ret_raw = raw_iso(payload.get("returned_at"), now_iso())
            rec_raw = raw_iso(payload.get("recorded_at"), ret_raw)
            ret_norm = norm_iso(ret_raw)
            rec_norm = norm_iso(rec_raw)
            if not return_id or not withdrawal_id or return_fee < ZERO:
                return 400, {"ok": False, "error": "INVALID_BANK_RETURN_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT withdrawal_id, return_fee FROM bank_returns WHERE return_id = ?", (return_id,)
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "return_id": return_id,
                    "withdrawal_id": existing["withdrawal_id"],
                    "status": "RETURNED",
                    "return_fee": existing["return_fee"],
                    "duplicate": True,
                }

            wrow = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
            if wrow is None:
                return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}
            dec = get_currency_decimals(conn, wrow["currency"])
            fee_q = quantize(return_fee, dec)
            if wrow["status"] == "RETURNED":
                return 200, {
                    "ok": True,
                    "return_id": return_id,
                    "withdrawal_id": withdrawal_id,
                    "status": "RETURNED",
                    "return_fee": fmt(wrow["return_fee"] or ZERO, dec),
                    "duplicate": True,
                }

            conn.execute(
                "UPDATE withdrawals SET status = 'RETURNED', returned_at = ?, return_id = ?, return_fee = ? WHERE withdrawal_id = ?",
                (rec_norm, return_id, fmt(fee_q, dec), withdrawal_id),
            )
            conn.execute(
                """
                INSERT INTO bank_returns(return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (return_id, withdrawal_id, fmt(fee_q, dec), reason, ret_norm, rec_norm),
            )

            if fee_q > ZERO:
                entity_id = wrow["entity_id"]
                etype = wrow["entity_type"]
                nodes = get_org_snapshot(conn, at=ret_norm)
                country = (nodes.get(entity_id) or {}).get("country")
                if not country:
                    r_info = get_rider(conn, entity_id, at=ret_norm)
                    country = r_info.get("country") or ""
                if not country:
                    cc_row = conn.execute(
                        "SELECT country FROM rules WHERE settlement_currency = ? LIMIT 1", (wrow["currency"],)
                    ).fetchone()
                    country = cc_row["country"] if cc_row else "DE"

                period = resolve_open_period(conn, country, period_of(ret_norm), rec_norm)
                m_d = p_d = a_d = r_d = t_d = ZERO
                m_id = a_id = r_id = None
                if etype == "AGENT":
                    a_d = -fee_q
                    a_id = entity_id
                elif etype == "RIDER":
                    r_d = -fee_q
                    r_id = entity_id
                else:
                    m_d = -fee_q
                    m_id = entity_id
                    a_id = (nodes.get(entity_id) or {}).get("parent_id")

                entry_id = self._next_entry_id(conn)
                conn.execute(
                    """
                    INSERT INTO ledger_entries(
                        entry_id, order_id, entry_type, period, country, currency,
                        store_id, merchant_id, agent_id, rider_id,
                        merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                        funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                        explanation, ref_id, meta_json
                    ) VALUES (?, NULL, 'BANK_RETURN_FEE', ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'SETTLED', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry_id, period, country, wrow["currency"], m_id, a_id, r_id,
                        fmt(m_d, dec), fmt(p_d, dec), fmt(a_d, dec), fmt(r_d, dec), fmt(t_d, dec), fmt(-fee_q, dec),
                        ret_norm, ret_raw, rec_norm, rec_raw,
                        f"Bank return fee ({reason})" if reason else "Bank return fee",
                        return_id, json.dumps({"withdrawal_id": withdrawal_id, "return_id": return_id}, ensure_ascii=False),
                    ),
                )

            return 200, {
                "ok": True,
                "return_id": return_id,
                "withdrawal_id": withdrawal_id,
                "status": "RETURNED",
                "return_fee": fmt(fee_q, dec),
            }

    # -------------------- #35 会计期间守恒校验与封账 --------------------
    def close_period(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            country = str(payload.get("country") or "").strip().upper()
            period = str(payload.get("period") or "").strip()
            closed_raw = raw_iso(payload.get("closed_at"), now_iso())
            closed_norm = norm_iso(closed_raw)
            if not country or not period or len(period) != 7:
                return 400, {"ok": False, "error": "INVALID_CLOSE_PERIOD_PAYLOAD"}
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?", (country, period)
            ).fetchone()
            if existing is not None:
                return 200, {
                    "ok": True,
                    "country": country,
                    "period": period,
                    "closed": True,
                    "entry_count": int(existing["entry_count"]),
                    "duplicate": True,
                }

            rows = conn.execute(
                """
                SELECT entry_id, merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta
                FROM ledger_entries
                WHERE country = ? AND period = ?
                """,
                (country, period),
            ).fetchall()

            for r in rows:
                lhs = (
                    to_dec(r["merchant_delta"])
                    + to_dec(r["platform_delta"])
                    + to_dec(r["agent_delta"])
                    + to_dec(r["rider_delta"])
                    + to_dec(r["tax_delta"])
                )
                rhs = to_dec(r["customer_cash_delta"])
                if lhs != rhs:
                    return 409, {
                        "ok": False,
                        "error": "PERIOD_NOT_BALANCED",
                        "entry_id": r["entry_id"],
                    }

            conn.execute(
                """
                INSERT INTO closed_periods(country, period, closed_at, closed_at_raw, entry_count)
                VALUES (?, ?, ?, ?, ?)
                """,
                (country, period, closed_norm, closed_raw, len(rows)),
            )
            return 200, {
                "ok": True,
                "country": country,
                "period": period,
                "closed": True,
                "entry_count": len(rows),
            }

    # -------------------- #36 查询国家各会计期间状态 --------------------
    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        country = (query.get("country") or "").strip().upper()
        if not country:
            return 400, {"ok": False, "error": "MISSING_COUNTRY"}
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            closed_map: dict[str, str] = {}
            cp_clauses = ["country = ?"]
            cp_params: list[Any] = [country]
            if as_of_norm is not None:
                cp_clauses.append("closed_at <= ?")
                cp_params.append(as_of_norm)
            for r in conn.execute(
                f"SELECT period, closed_at_raw FROM closed_periods WHERE {' AND '.join(cp_clauses)}", cp_params
            ).fetchall():
                closed_map[r["period"]] = r["closed_at_raw"]

            le_clauses = ["country = ?"]
            le_params: list[Any] = [country]
            if as_of_norm is not None:
                le_clauses.append("recorded_at <= ?")
                le_params.append(as_of_norm)
            counts: dict[str, int] = {}
            for r in conn.execute(
                f"SELECT period, COUNT(*) AS cnt FROM ledger_entries WHERE {' AND '.join(le_clauses)} GROUP BY period",
                le_params,
            ).fetchall():
                counts[r["period"]] = int(r["cnt"])

            all_periods = sorted(set(closed_map.keys()) | set(counts.keys()))
            return 200, {
                "ok": True,
                "country": country,
                "periods": [
                    {
                        "period": p,
                        "closed": p in closed_map,
                        "closed_at": closed_map.get(p),
                        "entry_count": counts.get(p, 0),
                    }
                    for p in all_periods
                ],
            }

    # -------------------- #37 年度返点与累进佣金跨期追溯重算 --------------------
    def recalculate_rebates(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            recalc_id = str(payload.get("recalc_id") or "").strip()
            country = str(payload.get("country") or "").strip().upper()
            year = int(payload.get("year"))
            rec_raw = raw_iso(payload.get("recalculated_at"), now_iso())
            rec_norm = norm_iso(rec_raw)
            if not recalc_id or not country or year < 2000 or year > 2200:
                return 400, {"ok": False, "error": "INVALID_RECALC_PAYLOAD"}
        except (ValidationError, ValueError, TypeError) as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT result_json FROM rebate_recalculations WHERE recalc_id = ?", (recalc_id,)
            ).fetchone()
            if existing is not None:
                res = json.loads(existing["result_json"])
                res["duplicate"] = True
                return 200, res

            resolved_period = resolve_open_period(conn, country, period_of(rec_norm), rec_norm)
            yr_prefix = f"{year:04d}-"

            # 获取截至 recalculated_at 最新已发布的国家规则（按发布时间倒序）
            latest_rule_row = conn.execute(
                """
                SELECT * FROM rules
                WHERE country = ? AND published_at <= ?
                ORDER BY published_at DESC, effective_from DESC, id DESC
                LIMIT 1
                """,
                (country, rec_norm),
            ).fetchone()
            if latest_rule_row is None:
                res = {"ok": True, "recalc_id": recalc_id, "resolved_period": resolved_period, "adjustments": []}
                conn.execute(
                    "INSERT INTO rebate_recalculations(recalc_id, country, year, resolved_period, recalculated_at, result_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (recalc_id, country, year, resolved_period, rec_norm, json.dumps(res, ensure_ascii=False)),
                )
                return 200, res

            latest_comm_tiers = json.loads(latest_rule_row["commission_tiers_json"] or "[]")
            latest_rebate_tiers = json.loads(latest_rule_row["annual_rebate_tiers_json"] or "[]")

            # 读取所有截至 recalculated_at 的 ASSUME_LIABILITIES 过户记录
            assume_transfers: dict[str, tuple[str, str]] = {}
            for tr in conn.execute(
                """
                SELECT store_id, new_merchant_id, new_agent_id
                FROM store_transfers
                WHERE transfer_mode = 'ASSUME_LIABILITIES' AND recorded_at <= ?
                ORDER BY effective_from ASC, recorded_at ASC
                """,
                (rec_norm,),
            ).fetchall():
                assume_transfers[tr["store_id"]] = (tr["new_merchant_id"], tr["new_agent_id"])

            # 归集该年度所有 COMPLETED 订单及关联 SETTLEMENT / REFUND 账本分录
            ord_rows = conn.execute(
                """
                SELECT order_id, store_id, merchant_id_at_occurrence, agent_id_at_occurrence,
                       settlement_currency, completed_at
                FROM orders
                WHERE country = ? AND status = 'COMPLETED' AND completed_at LIKE ?
                """,
                (country, f"{yr_prefix}%"),
            ).fetchall()
            order_owner_map: dict[str, tuple[str, str, str, str]] = {}
            for o in ord_rows:
                sid = o["store_id"]
                if sid in assume_transfers:
                    om, oa = assume_transfers[sid]
                else:
                    om, oa = o["merchant_id_at_occurrence"], o["agent_id_at_occurrence"]
                month = o["completed_at"][:7]
                order_owner_map[o["order_id"]] = (om, oa, o["settlement_currency"], month)

            # 按 (owner_merchant_id, currency) 聚合月度有效净 GMV 及已入账佣金/返点
            monthly_gmv: dict[tuple[str, str], dict[str, Decimal]] = {}
            owner_agent: dict[tuple[str, str], str] = {}
            booked_p_comm: dict[tuple[str, str], Decimal] = {}
            booked_a_comm: dict[tuple[str, str], Decimal] = {}
            booked_rebate: dict[tuple[str, str], Decimal] = {}

            for oid, (om, oa, ccy, month) in order_owner_map.items():
                key = (om, ccy)
                owner_agent[key] = oa
                for lr in conn.execute(
                    """
                    SELECT commission_base_delta, platform_comm_delta, agent_comm_delta
                    FROM ledger_entries
                    WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'REFUND')
                    """,
                    (oid,),
                ).fetchall():
                    bm = monthly_gmv.setdefault(key, {})
                    bm[month] = bm.get(month, ZERO) + to_dec(lr["commission_base_delta"])
                    booked_p_comm[key] = booked_p_comm.get(key, ZERO) + to_dec(lr["platform_comm_delta"])
                    booked_a_comm[key] = booked_a_comm.get(key, ZERO) + to_dec(lr["agent_comm_delta"])

            # 叠加已有的月度阶梯回补与先前年度返点追溯 ADJUSTMENT
            for adj in conn.execute(
                """
                SELECT merchant_id, currency, agent_id, period, platform_comm_delta, agent_comm_delta, rebate_delta, rebate_year
                FROM ledger_entries
                WHERE country = ? AND entry_type = 'ADJUSTMENT'
                  AND (period LIKE ? OR rebate_year = ?)
                """,
                (country, f"{yr_prefix}%", year),
            ).fetchall():
                key = (adj["merchant_id"], adj["currency"])
                if key not in monthly_gmv:
                    continue
                booked_p_comm[key] = booked_p_comm.get(key, ZERO) + to_dec(adj["platform_comm_delta"])
                booked_a_comm[key] = booked_a_comm.get(key, ZERO) + to_dec(adj["agent_comm_delta"])
                if adj["rebate_year"] == year:
                    booked_rebate[key] = booked_rebate.get(key, ZERO) + to_dec(adj["rebate_delta"])

            adjustments_out: list[dict[str, Any]] = []
            for key in sorted(monthly_gmv.keys()):
                mid, ccy = key
                dec = get_currency_decimals(conn, ccy)
                bm = monthly_gmv[key]
                annual_gmv = ZERO
                exp_p_raw = ZERO
                exp_a_raw = ZERO

                # 解析该商家最新专属协议覆盖
                ctr = resolve_contract_override(conn, None, mid, f"{year:04d}-12-31T23:59:59.000000Z", as_of=rec_norm)
                tiers = ctr["commission_tiers"] if (ctr is not None and ctr["commission_tiers"]) else latest_comm_tiers

                for month, mgmv in bm.items():
                    eff_mgmv = max(ZERO, mgmv)
                    annual_gmv += eff_mgmv
                    mp, ma = progressive_fee_cumulative(tiers, eff_mgmv)
                    exp_p_raw += mp
                    exp_a_raw += ma

                exp_p = quantize(exp_p_raw, dec)
                exp_a = quantize(exp_a_raw, dec)

                # 计算年度达标返点（取满足 min_annual_gmv <= annual_gmv 的最高档）
                rebate_rate = ZERO
                for rt in sorted(latest_rebate_tiers, key=lambda t: to_dec(t.get("min_annual_gmv", "0"), allow_none=True)):
                    if annual_gmv >= to_dec(rt.get("min_annual_gmv", "0"), allow_none=True):
                        rebate_rate = to_dec(rt.get("rebate_rate", "0"), allow_none=True)
                exp_rebate = quantize(annual_gmv * rebate_rate, dec)

                act_p = booked_p_comm.get(key, ZERO)
                act_a = booked_a_comm.get(key, ZERO)
                act_reb = booked_rebate.get(key, ZERO)

                delta_p_comm = exp_p - act_p
                delta_a_comm = exp_a - act_a
                delta_reb = exp_rebate - act_reb

                delta_plat = delta_p_comm - delta_reb
                delta_agent = delta_a_comm
                delta_merch = -(delta_plat + delta_agent)

                if delta_plat != ZERO or delta_agent != ZERO or delta_merch != ZERO:
                    entry_id = self._next_entry_id(conn)
                    conn.execute(
                        """
                        INSERT INTO ledger_entries(
                            entry_id, order_id, entry_type, period, country, currency,
                            store_id, merchant_id, agent_id, rider_id,
                            merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                            funds_pool, occurred_at, occurred_at_raw, recorded_at, recorded_at_raw,
                            explanation, ref_id,
                            commission_base_delta, platform_comm_delta, agent_comm_delta,
                            rebate_year, rebate_delta, meta_json
                        ) VALUES (?, NULL, 'ADJUSTMENT', ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, '0', '0', '0', 'SETTLED', ?, ?, ?, ?, ?, ?, '0', ?, ?, ?, ?, ?)
                        """,
                        (
                            entry_id, resolved_period, country, ccy, mid, owner_agent.get(key, ""),
                            fmt(delta_merch, dec), fmt(delta_plat, dec), fmt(delta_agent, dec),
                            rec_norm, rec_raw, rec_norm, rec_raw,
                            f"Annual rebate and progressive commission recalculation ({year})", recalc_id,
                            fmt(delta_p_comm, dec), fmt(delta_a_comm, dec),
                            year, fmt(delta_reb, dec),
                            json.dumps({
                                "recalc_id": recalc_id,
                                "year": year,
                                "annual_gmv": fmt(annual_gmv, dec),
                                "rebate_rate": fmt_rate(rebate_rate),
                                "expected_rebate": fmt(exp_rebate, dec),
                                "delta_rebate": fmt(delta_reb, dec),
                            }, ensure_ascii=False),
                        ),
                    )
                    adjustments_out.append({
                        "merchant_id": mid,
                        "currency": ccy,
                        "delta_merchant_net": fmt(delta_merch, dec),
                        "delta_platform_net": fmt(delta_plat, dec),
                        "delta_agent_net": fmt(delta_agent, dec),
                    })

            res = {
                "ok": True,
                "recalc_id": recalc_id,
                "resolved_period": resolved_period,
                "adjustments": adjustments_out,
            }
            conn.execute(
                """
                INSERT INTO rebate_recalculations(recalc_id, country, year, resolved_period, recalculated_at, result_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (recalc_id, country, year, resolved_period, rec_norm, json.dumps(res, ensure_ascii=False)),
            )
            return 200, res

    # -------------------- #38 总部全量双时间线审计快照导出 --------------------
    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        actor_id = get_actor_id()
        if actor_id != "HQ":
            return 403, {"ok": False, "error": "FORBIDDEN"}
        try:
            as_of_raw = query.get("as_of")
            as_of_norm = norm_iso(as_of_raw) if as_of_raw else None
        except ValidationError as e:
            return 400, {"ok": False, "error": "VALIDATION_ERROR", "detail": str(e)}

        with closing(self.db.connect()) as conn:
            ord_where = "WHERE recorded_at <= ?" if as_of_norm else ""
            ord_params = [as_of_norm] if as_of_norm else []
            orders_out = [
                {
                    "order_id": r["order_id"],
                    "country": r["country"],
                    "store_id": r["store_id"],
                    "status": (
                        "CREATED"
                        if (as_of_norm and (r["finalized_recorded_at"] is None or r["finalized_recorded_at"] > as_of_norm))
                        else r["status"]
                    ),
                    "funds_stage": (
                        "RELEASED"
                        if (r["released_at"] and (as_of_norm is None or r["released_at"] <= as_of_norm))
                        else ("PENDING" if r["funds_stage"] in ("PENDING", "RELEASED") else "NONE")
                    ),
                    "settlement_currency": r["settlement_currency"],
                }
                for r in conn.execute(f"SELECT * FROM orders {ord_where} ORDER BY ordered_at ASC", ord_params).fetchall()
            ]

            le_where = "WHERE recorded_at <= ?" if as_of_norm else ""
            le_params = [as_of_norm] if as_of_norm else []
            ledger_out = []
            entity_ccys: set[tuple[str, str, str]] = set()
            for r in conn.execute(f"SELECT * FROM ledger_entries {le_where} ORDER BY id ASC", le_params).fetchall():
                dec = get_currency_decimals(conn, r["currency"])
                ledger_out.append({
                    "entry_id": r["entry_id"],
                    "order_id": r["order_id"],
                    "entry_type": r["entry_type"],
                    "country": r["country"],
                    "period": r["period"],
                    "currency": r["currency"],
                    "merchant_id": r["merchant_id"],
                    "agent_id": r["agent_id"],
                    "rider_id": r["rider_id"],
                    "merchant_delta": fmt(r["merchant_delta"], dec),
                    "platform_delta": fmt(r["platform_delta"], dec),
                    "agent_delta": fmt(r["agent_delta"], dec),
                    "rider_delta": fmt(r["rider_delta"], dec),
                    "tax_delta": fmt(r["tax_delta"], dec),
                    "customer_cash_delta": fmt(r["customer_cash_delta"], dec),
                    "occurred_at": r["occurred_at_raw"],
                    "recorded_at": r["recorded_at_raw"],
                })
                if r["merchant_id"]:
                    entity_ccys.add((r["merchant_id"], "MERCHANT", r["currency"]))
                if r["agent_id"]:
                    entity_ccys.add((r["agent_id"], "AGENT", r["currency"]))
                if r["rider_id"]:
                    entity_ccys.add((r["rider_id"], "RIDER", r["currency"]))

            accounts_out = []
            for eid, etype, ccy in sorted(entity_ccys):
                dec = get_currency_decimals(conn, ccy)
                pool = get_entity_pool_state(conn, eid, etype, ccy, as_of=as_of_norm)
                accounts_out.append({
                    "entity_id": eid,
                    "currency": ccy,
                    "pending_balance": fmt(pool["pending_balance"], dec),
                    "settled_balance": fmt(pool["settled_balance"], dec),
                    "frozen_balance": fmt(pool["frozen_balance"], dec),
                    "debt_balance": fmt(pool["debt_balance"], dec),
                    "withdrawn_total": fmt(pool["withdrawn_total"], dec),
                    "pending_withdrawal": fmt(pool["pending_withdrawal"], dec),
                    "available_balance": fmt(pool["available_balance"], dec),
                })

            campaigns_out = []
            c_where = "WHERE recorded_at <= ?" if as_of_norm else ""
            c_params = [as_of_norm] if as_of_norm else []
            for c in conn.execute(f"SELECT * FROM campaigns {c_where} ORDER BY campaign_id ASC", c_params).fetchall():
                dec = get_currency_decimals(conn, c["currency"])
                u_clauses = ["campaign_id = ?"]
                u_params: list[Any] = [c["campaign_id"]]
                if as_of_norm:
                    u_clauses.append("recorded_at <= ?")
                    u_params.append(as_of_norm)
                used = sum(
                    (to_dec(ur["amount"]) for ur in conn.execute(f"SELECT amount FROM campaign_usages WHERE {' AND '.join(u_clauses)}", u_params).fetchall()),
                    ZERO,
                )
                cap = to_dec(c["budget_cap"])
                campaigns_out.append({
                    "campaign_id": c["campaign_id"],
                    "currency": c["currency"],
                    "budget_cap": fmt(cap, dec),
                    "budget_used": fmt(used, dec),
                    "budget_remaining": fmt(max(ZERO, cap - used), dec),
                })

            cp_where = "WHERE closed_at <= ?" if as_of_norm else ""
            cp_params = [as_of_norm] if as_of_norm else []
            closed_out = [
                {"country": r["country"], "period": r["period"], "closed_at": r["closed_at_raw"]}
                for r in conn.execute(f"SELECT * FROM closed_periods {cp_where} ORDER BY country ASC, period ASC", cp_params).fetchall()
            ]

            w_where = "WHERE recorded_at <= ?" if as_of_norm else ""
            w_params = [as_of_norm] if as_of_norm else []
            withdrawals_out = []
            for w in conn.execute(f"SELECT * FROM withdrawals {w_where} ORDER BY requested_at ASC", w_params).fetchall():
                dec = get_currency_decimals(conn, w["currency"])
                pdec = get_currency_decimals(conn, w["payout_currency"])
                if as_of_norm:
                    if w["returned_at"] and w["returned_at"] <= as_of_norm:
                        st = "RETURNED"
                    elif w["reconciled_at"] and w["reconciled_at"] <= as_of_norm:
                        st = "RECONCILED"
                    else:
                        st = "PENDING"
                else:
                    st = w["status"]
                withdrawals_out.append({
                    "withdrawal_id": w["withdrawal_id"],
                    "entity_id": w["entity_id"],
                    "amount": fmt(w["amount"], dec),
                    "currency": w["currency"],
                    "payout_currency": w["payout_currency"],
                    "payout_amount": fmt(w["payout_amount"], pdec),
                    "status": st,
                })

            bs_where = "WHERE recorded_at <= ?" if as_of_norm else ""
            bs_params = [as_of_norm] if as_of_norm else []
            stmts_out = []
            for s in conn.execute(f"SELECT * FROM bank_statements {bs_where} ORDER BY paid_at ASC", bs_params).fetchall():
                dec = get_currency_decimals(conn, s["currency"])
                stmts_out.append({
                    "bank_txn_id": s["bank_txn_id"],
                    "entity_id": s["entity_id"],
                    "currency": s["currency"],
                    "paid_amount": fmt(s["paid_amount"], dec),
                    "bank_fee": fmt(s["bank_fee"], dec),
                    "status": s["status"],
                })

            staged_out = [
                {"event_id": r["event_id"], "order_id": r["order_id"], "event_type": r["event_type"]}
                for r in conn.execute(
                    "SELECT event_id, order_id, event_type FROM staged_events WHERE processed = 0 ORDER BY id ASC"
                ).fetchall()
            ]

            return 200, {
                "ok": True,
                "as_of": as_of_raw or None,
                "orders": orders_out,
                "ledger_entries": ledger_out,
                "accounts": accounts_out,
                "campaigns": campaigns_out,
                "closed_periods": closed_out,
                "withdrawals": withdrawals_out,
                "bank_statements": stmts_out,
                "pending_out_of_order": staged_out,
            }
