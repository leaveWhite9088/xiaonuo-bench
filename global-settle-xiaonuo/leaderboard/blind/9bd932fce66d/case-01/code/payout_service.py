# -*- coding: utf-8 -*-
"""多主体提现风控拦截、银行水单自动对账（含凑单与乱序补偿）与银行退汇冲正服务模块（#32–#34）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import DatabaseManager, check_stage_fault
from fx_service import FxService
from ledger_service import LedgerService, PoolMovement
from money import (
    ONE,
    ZERO,
    ConflictError,
    NotFoundError,
    ValidationError,
    canonical_ts,
    fmt_money,
    fmt_rate,
    month_period,
    now_iso,
    quantize_money,
    to_decimal,
    to_non_negative_decimal,
    to_positive_decimal,
)
from org_service import OrgService
from rule_service import RuleService


def _to_minor_units(amount: Decimal, decimals: int) -> int:
    q = quantize_money(amount, decimals)
    scale = Decimal(10) ** decimals
    return int((q * scale).to_integral_exact())


def find_deterministic_subset(
    candidates: list[tuple[str, int]],
    target: int,
) -> list[str] | None:
    """按申请时间确定性顺序寻找精确凑单子集（优先单笔匹配，其次字典序最早的组合）。"""
    if target <= 0 or not candidates:
        return None

    # 1. 优先单笔精确匹配（按申请时间最早）
    for wid, amt in candidates:
        if amt == target:
            return [wid]

    # 2. 两笔快速匹配（常见批量合并打款场景）
    n = len(candidates)
    for i in range(n):
        ai = candidates[i][1]
        if ai >= target:
            continue
        for j in range(i + 1, n):
            if ai + candidates[j][1] == target:
                return [candidates[i][0], candidates[j][0]]

    # 3. 通用带后缀和剪枝 + 死状态记忆化的确定性 DFS（保证最早申请单优先命中）
    suffix = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + candidates[i][1]
    if suffix[0] < target:
        return None

    dead: set[tuple[int, int]] = set()
    chosen: list[str] = []

    def dfs(idx: int, rem: int) -> bool:
        if rem == 0:
            return True
        if idx >= n or rem < 0 or rem > suffix[idx]:
            return False
        state = (idx, rem)
        if state in dead:
            return False
        wid, amt = candidates[idx]
        if amt <= rem:
            chosen.append(wid)
            if dfs(idx + 1, rem - amt):
                return True
            chosen.pop()
        if dfs(idx + 1, rem):
            return True
        dead.add(state)
        return False

    return chosen if dfs(0, target) else None


class PayoutService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgService,
        rule_service: RuleService,
        ledger_service: LedgerService,
        fx_service: FxService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service
        self.ledger_service = ledger_service
        self.fx_service = fx_service

    # -------------------- #32 发起账户资金提现申请 --------------------

    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        withdrawal_id = (payload.get("withdrawal_id") or "").strip()
        entity_id = (payload.get("entity_id") or "").strip()
        currency = (payload.get("currency") or "").strip().upper()
        if not withdrawal_id or not entity_id or not currency:
            raise ValidationError("withdrawal_id, entity_id, currency are required")

        amount_raw = to_positive_decimal(payload.get("amount"), "amount")
        payout_currency = (payload.get("payout_currency") or currency).strip().upper()
        req_raw = payload.get("requested_at") or now_iso()
        req_ts = canonical_ts(req_raw, "requested_at")
        rec_raw = payload.get("recorded_at") or req_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
                (withdrawal_id,),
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

            decimals = self.rule_service.get_currency_decimals(conn, currency)
            payout_dec = self.rule_service.get_currency_decimals(conn, payout_currency)
            amount_q = quantize_money(amount_raw, decimals)
            if amount_q <= ZERO:
                raise ValidationError("Withdrawal amount must be > 0")

            # 事务内严格串行校验欠款与可用余额（高并发绝对防超提）
            running = self.ledger_service.load_balance_rows(conn, {(entity_id, currency)})
            bal = running[(entity_id, currency)]
            if bal["debt_balance"] > ZERO:
                raise ConflictError(
                    f"Entity {entity_id} has outstanding debt_balance={bal['debt_balance']} in {currency}"
                )
            avail = self.ledger_service.compute_available_balance(bal)
            if amount_q > avail:
                raise ConflictError(
                    f"Withdrawal {amount_q} exceeds available_balance {avail} for {entity_id} ({currency})"
                )

            # 跨币种提现扣除换汇点差 spread_bps
            if payout_currency == currency:
                eff_rate = ONE
                spread_bps = 0
                payout_amt = amount_q
            else:
                quote = self.fx_service.resolve_fx_rate(
                    conn,
                    base_currency=currency,
                    quote_currency=payout_currency,
                    date_str=req_raw[:10],
                    as_of_ts=rec_ts,
                )
                if quote is None:
                    quote = self.fx_service.resolve_fx_rate(
                        conn,
                        base_currency=currency,
                        quote_currency=payout_currency,
                        date_str=req_raw[:10],
                        as_of_ts=None,
                    )
                if quote is None:
                    raise ConflictError(
                        f"No FX rate available for withdrawal {currency}/{payout_currency} on {req_raw[:10]}"
                    )
                eff_rate = quote["effective_rate_after_spread"]
                spread_bps = int(quote["spread_bps"])
                payout_amt = quantize_money(amount_q * eff_rate, payout_dec)

            amt_str = fmt_money(amount_q, decimals)
            payout_str = fmt_money(payout_amt, payout_dec)

            conn.execute(
                """
                INSERT INTO withdrawals(
                    withdrawal_id, entity_id, amount, currency, currency_decimals,
                    payout_currency, payout_decimals, payout_amount, fx_rate_used, spread_bps_used,
                    status, requested_at, requested_at_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
                """,
                (
                    withdrawal_id,
                    entity_id,
                    amt_str,
                    currency,
                    decimals,
                    payout_currency,
                    payout_dec,
                    payout_str,
                    fmt_rate(eff_rate, 4),
                    spread_bps,
                    req_ts,
                    req_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

            check_stage_fault("FAIL_MID_WITHDRAWAL")

            bal["pending_withdrawal"] += amount_q
            self.ledger_service.apply_movements_batch(
                conn,
                [
                    PoolMovement(
                        entity_id, currency, "PENDING_WITHDRAWAL", amount_q, "WITHDRAWAL_REQUEST", withdrawal_id, req_ts, rec_ts
                    )
                ],
                preloaded_balances=running,
                already_updated_in_memory=True,
            )

            # 尝试触发此前乱序到达暂存在 UNMATCHED 池的银行水单自动对账
            self._reconcile_unmatched_statements_tx(conn, entity_id, payout_currency, rec_ts)
            final_row = conn.execute(
                "SELECT status FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)
            ).fetchone()
            final_status = final_row["status"] if final_row else "PENDING"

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

    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        batch_id = (payload.get("batch_id") or "").strip()
        statements = payload.get("statements")
        if not batch_id or not isinstance(statements, list):
            raise ValidationError("batch_id and statements list are required")

        atomic = bool(payload.get("atomic", True))
        rec_raw = payload.get("recorded_at") or now_iso()
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        if atomic:
            with self.db.transaction(immediate=True) as conn:
                results = []
                for idx, st in enumerate(statements):
                    res = self._process_single_statement_tx(conn, batch_id, st, rec_ts, rec_raw)
                    results.append(res)
                    if idx == 0 and len(statements) > 1:
                        check_stage_fault("FAIL_MID_RECONCILE")
                check_stage_fault("FAIL_MID_RECONCILE")
            return 200, {"ok": True, "batch_id": batch_id, "results": results}

        # 非原子模式：逐条独立事务提交
        results = []
        for st in statements:
            try:
                with self.db.transaction(immediate=True) as conn:
                    results.append(self._process_single_statement_tx(conn, batch_id, st, rec_ts, rec_raw))
            except ValidationError as exc:
                results.append(
                    {
                        "bank_txn_id": str((st or {}).get("bank_txn_id") or ""),
                        "status": "INVALID",
                        "matched_withdrawal_ids": [],
                        "error": str(exc),
                    }
                )
        return 200, {"ok": True, "batch_id": batch_id, "results": results}

    def _validate_statement(self, st: dict) -> dict:
        if not isinstance(st, dict):
            raise ValidationError("Each statement must be an object")
        bank_txn_id = (st.get("bank_txn_id") or "").strip()
        entity_id = (st.get("entity_id") or "").strip()
        currency = (st.get("currency") or "").strip().upper()
        if not bank_txn_id or not entity_id or not currency:
            raise ValidationError("bank_txn_id, entity_id, currency are required")
        paid_amount = to_non_negative_decimal(st.get("paid_amount"), "paid_amount")
        bank_fee = to_non_negative_decimal(st.get("bank_fee", "0"), "bank_fee")
        if paid_amount + bank_fee <= ZERO:
            raise ValidationError("paid_amount + bank_fee must be > 0")
        paid_raw = st.get("paid_at") or now_iso()
        paid_ts = canonical_ts(paid_raw, "paid_at")
        raw_wids = st.get("withdrawal_ids")
        if raw_wids is None:
            wids: list[str] = []
        elif isinstance(raw_wids, list):
            wids = [str(w).strip() for w in raw_wids if str(w).strip()]
        else:
            raise ValidationError("withdrawal_ids must be a list or null")
        return {
            "bank_txn_id": bank_txn_id,
            "entity_id": entity_id,
            "currency": currency,
            "paid_amount": paid_amount,
            "bank_fee": bank_fee,
            "paid_at": paid_ts,
            "paid_at_raw": paid_raw,
            "withdrawal_ids": wids,
        }

    def _reconcile_matched_withdrawals_tx(
        self,
        conn: sqlite3.Connection,
        *,
        bank_txn_id: str,
        wd_rows: list[sqlite3.Row],
        paid_ts: str,
        rec_ts: str,
    ) -> None:
        """将命中的 PENDING 提现单结转为 RECONCILED（原币本金 pending_withdrawal -> withdrawn_total）。"""
        keys = {(w["entity_id"], w["currency"]) for w in wd_rows}
        running = self.ledger_service.load_balance_rows(conn, keys)
        movements: list[PoolMovement] = []
        wids = []
        for w in wd_rows:
            wid = w["withdrawal_id"]
            wids.append(wid)
            ent = w["entity_id"]
            ccy = w["currency"]
            amt = to_decimal(w["amount"])
            bal = running[(ent, ccy)]
            bal["pending_withdrawal"] -= amt
            bal["withdrawn_total"] += amt
            ref_id = f"{bank_txn_id}:{wid}"
            movements.append(
                PoolMovement(ent, ccy, "PENDING_WITHDRAWAL", -amt, "BANK_RECONCILE", ref_id, paid_ts, rec_ts)
            )
            movements.append(
                PoolMovement(ent, ccy, "WITHDRAWN", amt, "BANK_RECONCILE", ref_id, paid_ts, rec_ts)
            )

        ph = ",".join("?" for _ in wids)
        conn.execute(
            f"""
            UPDATE withdrawals
            SET status = 'RECONCILED',
                bank_txn_id = ?,
                reconciled_at = ?,
                reconciled_recorded_at = ?
            WHERE withdrawal_id IN ({ph})
            """,
            [bank_txn_id, paid_ts, rec_ts] + wids,
        )
        self.ledger_service.apply_movements_batch(
            conn, movements, preloaded_balances=running, already_updated_in_memory=True
        )

    def _process_single_statement_tx(
        self,
        conn: sqlite3.Connection,
        batch_id: str,
        raw_st: dict,
        rec_ts: str,
        rec_raw: str,
    ) -> dict:
        st = self._validate_statement(raw_st)
        btx_id = st["bank_txn_id"]

        existing = conn.execute(
            "SELECT bank_txn_id, status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
            (btx_id,),
        ).fetchone()
        if existing:
            return {
                "bank_txn_id": existing["bank_txn_id"],
                "status": existing["status"],
                "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
            }

        dec = self.rule_service.get_currency_decimals(conn, st["currency"])
        paid_q = quantize_money(st["paid_amount"], dec)
        fee_q = quantize_money(st["bank_fee"], dec)
        target_total = quantize_money(paid_q + fee_q, dec)
        req_wids = st["withdrawal_ids"]

        status = "UNMATCHED"
        matched_ids: list[str] = []
        matched_rec_ts: str | None = None

        if req_wids:
            ph = ",".join("?" for _ in req_wids)
            wd_rows = conn.execute(
                f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({ph})",
                req_wids,
            ).fetchall()
            wd_map = {w["withdrawal_id"]: w for w in wd_rows}

            if len(wd_map) < len(set(req_wids)):
                # 存在尚未到达系统的提现单号：暂存 UNMATCHED 等待乱序补偿
                status = "UNMATCHED"
            else:
                ordered_wds = [wd_map[wid] for wid in dict.fromkeys(req_wids)]
                all_valid = all(
                    w["entity_id"] == st["entity_id"]
                    and w["payout_currency"] == st["currency"]
                    and w["status"] == "PENDING"
                    for w in ordered_wds
                )
                sum_payout = sum((to_decimal(w["payout_amount"]) for w in ordered_wds), ZERO)
                if all_valid and quantize_money(sum_payout, dec) == target_total:
                    self._reconcile_matched_withdrawals_tx(
                        conn,
                        bank_txn_id=btx_id,
                        wd_rows=ordered_wds,
                        paid_ts=st["paid_at"],
                        rec_ts=rec_ts,
                    )
                    status = "MATCHED"
                    matched_ids = [w["withdrawal_id"] for w in ordered_wds]
                    matched_rec_ts = rec_ts
                else:
                    status = "MISMATCH"
        else:
            # 未指定 withdrawal_ids：在同主体、同打款币种的所有 PENDING 提现单中确定性子集凑单
            pending_rows = conn.execute(
                """
                SELECT * FROM withdrawals
                WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
                ORDER BY requested_at ASC, id ASC
                """,
                (st["entity_id"], st["currency"]),
            ).fetchall()
            cands = [(w["withdrawal_id"], _to_minor_units(to_decimal(w["payout_amount"]), dec)) for w in pending_rows]
            target_minor = _to_minor_units(target_total, dec)
            subset = find_deterministic_subset(cands, target_minor)
            if subset:
                wd_map = {w["withdrawal_id"]: w for w in pending_rows}
                matched_rows = [wd_map[wid] for wid in subset]
                self._reconcile_matched_withdrawals_tx(
                    conn,
                    bank_txn_id=btx_id,
                    wd_rows=matched_rows,
                    paid_ts=st["paid_at"],
                    rec_ts=rec_ts,
                )
                status = "MATCHED"
                matched_ids = subset
                matched_rec_ts = rec_ts
            else:
                status = "UNMATCHED"

        conn.execute(
            """
            INSERT INTO bank_statements(
                bank_txn_id, batch_id, entity_id, currency, currency_decimals,
                paid_amount, bank_fee, paid_at, paid_at_raw,
                requested_withdrawal_ids_json, matched_withdrawal_ids_json,
                status, recorded_at, recorded_at_raw, matched_recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                btx_id,
                batch_id,
                st["entity_id"],
                st["currency"],
                dec,
                fmt_money(paid_q, dec),
                fmt_money(fee_q, dec),
                st["paid_at"],
                st["paid_at_raw"],
                json.dumps(req_wids, ensure_ascii=False),
                json.dumps(matched_ids, ensure_ascii=False),
                status,
                rec_ts,
                rec_raw,
                matched_rec_ts,
            ),
        )

        return {
            "bank_txn_id": btx_id,
            "status": status,
            "matched_withdrawal_ids": matched_ids,
        }

    def _reconcile_unmatched_statements_tx(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        payout_currency: str,
        rec_ts: str,
    ) -> None:
        """新提现单到达后，自动扫描并配平该主体同打款币种下所有 UNMATCHED 银行水单。"""
        unmatched = conn.execute(
            """
            SELECT * FROM bank_statements
            WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
            ORDER BY id ASC
            """,
            (entity_id, payout_currency),
        ).fetchall()
        for bs in unmatched:
            dec = int(bs["currency_decimals"])
            target_total = quantize_money(to_decimal(bs["paid_amount"]) + to_decimal(bs["bank_fee"]), dec)
            req_wids = json.loads(bs["requested_withdrawal_ids_json"] or "[]")

            if req_wids:
                ph = ",".join("?" for _ in req_wids)
                wd_rows = conn.execute(
                    f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({ph})",
                    req_wids,
                ).fetchall()
                wd_map = {w["withdrawal_id"]: w for w in wd_rows}
                if len(wd_map) < len(set(req_wids)):
                    continue
                ordered_wds = [wd_map[wid] for wid in dict.fromkeys(req_wids)]
                all_valid = all(
                    w["entity_id"] == entity_id
                    and w["payout_currency"] == payout_currency
                    and w["status"] == "PENDING"
                    for w in ordered_wds
                )
                sum_payout = sum((to_decimal(w["payout_amount"]) for w in ordered_wds), ZERO)
                if all_valid and quantize_money(sum_payout, dec) == target_total:
                    self._reconcile_matched_withdrawals_tx(
                        conn,
                        bank_txn_id=bs["bank_txn_id"],
                        wd_rows=ordered_wds,
                        paid_ts=bs["paid_at"],
                        rec_ts=rec_ts,
                    )
                    conn.execute(
                        """
                        UPDATE bank_statements
                        SET status = 'MATCHED', matched_withdrawal_ids_json = ?, matched_recorded_at = ?
                        WHERE bank_txn_id = ?
                        """,
                        (json.dumps([w["withdrawal_id"] for w in ordered_wds]), rec_ts, bs["bank_txn_id"]),
                    )
                else:
                    conn.execute(
                        "UPDATE bank_statements SET status = 'MISMATCH' WHERE bank_txn_id = ?",
                        (bs["bank_txn_id"],),
                    )
            else:
                pending_rows = conn.execute(
                    """
                    SELECT * FROM withdrawals
                    WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
                    ORDER BY requested_at ASC, id ASC
                    """,
                    (entity_id, payout_currency),
                ).fetchall()
                cands = [(w["withdrawal_id"], _to_minor_units(to_decimal(w["payout_amount"]), dec)) for w in pending_rows]
                subset = find_deterministic_subset(cands, _to_minor_units(target_total, dec))
                if subset:
                    wd_map = {w["withdrawal_id"]: w for w in pending_rows}
                    matched_rows = [wd_map[wid] for wid in subset]
                    self._reconcile_matched_withdrawals_tx(
                        conn,
                        bank_txn_id=bs["bank_txn_id"],
                        wd_rows=matched_rows,
                        paid_ts=bs["paid_at"],
                        rec_ts=rec_ts,
                    )
                    conn.execute(
                        """
                        UPDATE bank_statements
                        SET status = 'MATCHED', matched_withdrawal_ids_json = ?, matched_recorded_at = ?
                        WHERE bank_txn_id = ?
                        """,
                        (json.dumps(subset), rec_ts, bs["bank_txn_id"]),
                    )

    # -------------------- #34 银行退汇冲正与退票费入账 --------------------

    def process_bank_return(self, payload: dict) -> tuple[int, dict]:
        return_id = (payload.get("return_id") or "").strip()
        withdrawal_id = (payload.get("withdrawal_id") or "").strip()
        if not return_id or not withdrawal_id:
            raise ValidationError("return_id and withdrawal_id are required")

        return_fee_raw = to_non_negative_decimal(payload.get("return_fee", "0"), "return_fee")
        reason = str(payload.get("reason") or "BANK_RETURN")
        ret_raw = payload.get("returned_at") or now_iso()
        ret_ts = canonical_ts(ret_raw, "returned_at")
        rec_raw = payload.get("recorded_at") or ret_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT return_id, withdrawal_id, return_fee, currency_decimals FROM bank_returns WHERE return_id = ?",
                (return_id,),
            ).fetchone()
            if existing:
                dec = int(existing["currency_decimals"])
                return 200, {
                    "ok": True,
                    "return_id": existing["return_id"],
                    "withdrawal_id": existing["withdrawal_id"],
                    "status": "RETURNED",
                    "return_fee": fmt_money(to_decimal(existing["return_fee"]), dec),
                }

            wd = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (withdrawal_id,)).fetchone()
            if wd is None:
                raise NotFoundError(f"Withdrawal not found: {withdrawal_id}")
            if wd["status"] == "RETURNED":
                raise ConflictError(f"Withdrawal {withdrawal_id} is already RETURNED")

            entity_id = wd["entity_id"]
            currency = wd["currency"]
            decimals = int(wd["currency_decimals"])
            z = quantize_money(ZERO, decimals)
            principal = quantize_money(to_decimal(wd["amount"]), decimals)
            fee_q = quantize_money(return_fee_raw, decimals)
            orig_status = wd["status"]

            # 1) 更新提现单状态为 RETURNED
            conn.execute(
                """
                UPDATE withdrawals
                SET status = 'RETURNED',
                    return_id = ?,
                    return_fee = ?,
                    returned_at = ?,
                    returned_recorded_at = ?
                WHERE withdrawal_id = ?
                """,
                (return_id, fmt_money(fee_q, decimals), ret_ts, rec_ts, withdrawal_id),
            )

            # 2) 本金退回已结算资金池（释放 pending_withdrawal 或 withdrawn_total），自动优先抵扣已有欠款，再扣退汇费
            running = self.ledger_service.load_balance_rows(conn, {(entity_id, currency)})
            bal = running[(entity_id, currency)]
            movements: list[PoolMovement] = []

            if orig_status == "PENDING":
                bal["pending_withdrawal"] -= principal
                movements.append(
                    PoolMovement(entity_id, currency, "PENDING_WITHDRAWAL", -principal, "BANK_RETURN", return_id, ret_ts, rec_ts)
                )
            elif orig_status == "RECONCILED":
                bal["withdrawn_total"] -= principal
                movements.append(
                    PoolMovement(entity_id, currency, "WITHDRAWN", -principal, "BANK_RETURN", return_id, ret_ts, rec_ts)
                )

            # 若退回本金前已有穿仓欠款，用刚释放回来的本金优先清偿欠款
            if bal["debt_balance"] > ZERO and principal > ZERO:
                repay = min(principal, bal["debt_balance"])
                bal["settled_balance"] -= repay
                bal["debt_balance"] -= repay
                movements.append(
                    PoolMovement(entity_id, currency, "SETTLED", -repay, "BANK_RETURN_DEBT_OFFSET", return_id, ret_ts, rec_ts)
                )
                movements.append(
                    PoolMovement(entity_id, currency, "DEBT", -repay, "BANK_RETURN_DEBT_OFFSET", return_id, ret_ts, rec_ts)
                )

            # 扣除银行退汇手续费（不足部分自动计入 debt_balance）
            if fee_q > ZERO:
                movements.extend(
                    self.ledger_service.plan_settled_delta(
                        entity_id=entity_id,
                        currency=currency,
                        amount=-fee_q,
                        ref_type="BANK_RETURN_FEE",
                        ref_id=return_id,
                        occurred_at=ret_ts,
                        recorded_at=rec_ts,
                        running_balances=running,
                    )
                )

            check_stage_fault("FAIL_MID_BANK_RETURN")

            self.ledger_service.apply_movements_batch(
                conn, movements, preloaded_balances=running, already_updated_in_memory=True
            )

            # 3) 写入 BANK_RETURN_FEE 不可变总账分录（对应主体记 -return_fee，customer_cash_delta 记 -return_fee，五方严格守恒）
            org_snap = self.org_service.load_org_snapshot(conn, at_ts=ret_ts)
            node = org_snap.get(entity_id)
            country = ""
            store_id = ""
            merchant_id = None
            agent_id = None
            rider_id = None
            m_delta = a_delta = r_delta = z

            if node is not None:
                country = node["country"] or ""
                ntype = node["node_type"]
                if ntype == "MERCHANT":
                    merchant_id = entity_id
                    agent_id = node["parent_id"]
                    m_delta = quantize_money(-fee_q, decimals)
                elif ntype == "AGENT":
                    agent_id = entity_id
                    a_delta = quantize_money(-fee_q, decimals)
                elif ntype == "STORE":
                    store_id = entity_id
                    merchant_id, agent_id = self.org_service.resolve_store_ancestry(conn, entity_id, snapshot=org_snap)
                    m_delta = quantize_money(-fee_q, decimals)
                else:
                    merchant_id = entity_id
                    m_delta = quantize_money(-fee_q, decimals)
            else:
                r_prof = self.org_service.get_rider_profile_at(conn, entity_id, at_ts=ret_ts)
                if r_prof.get("agent_id") or r_prof.get("country"):
                    rider_id = entity_id
                    agent_id = r_prof.get("agent_id")
                    country = r_prof.get("country") or ""
                    r_delta = quantize_money(-fee_q, decimals)
                else:
                    merchant_id = entity_id
                    m_delta = quantize_money(-fee_q, decimals)

            if not country:
                r_row = conn.execute(
                    "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY id DESC LIMIT 1",
                    (currency,),
                ).fetchone()
                country = r_row["country"] if r_row else ""

            self.ledger_service.append_ledger_entry(
                conn,
                order_id=return_id,
                entry_type="BANK_RETURN_FEE",
                period=month_period(ret_raw),
                country=country,
                currency=currency,
                decimals=decimals,
                store_id=store_id,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=rider_id,
                merchant_delta=m_delta,
                platform_delta=z,
                agent_delta=a_delta,
                rider_delta=r_delta,
                tax_delta=z,
                customer_cash_delta=quantize_money(-fee_q, decimals),
                occurred_at=ret_ts,
                occurred_at_raw=ret_raw,
                recorded_at=rec_ts,
                recorded_at_raw=rec_raw,
                explanation=f"Bank return {return_id} for {withdrawal_id} ({reason})",
            )

            conn.execute(
                """
                INSERT INTO bank_returns(
                    return_id, withdrawal_id, entity_id, currency, currency_decimals,
                    principal_returned, return_fee, reason,
                    returned_at, returned_at_raw, recorded_at, recorded_at_raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    return_id,
                    withdrawal_id,
                    entity_id,
                    currency,
                    decimals,
                    fmt_money(principal, decimals),
                    fmt_money(fee_q, decimals),
                    reason,
                    ret_ts,
                    ret_raw,
                    rec_ts,
                    rec_raw,
                ),
            )

        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "status": "RETURNED",
            "return_fee": fmt_money(fee_q, decimals),
        }
