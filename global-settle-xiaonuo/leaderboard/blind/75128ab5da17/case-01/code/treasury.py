# -*- coding: utf-8 -*-
"""多主体提现风控、银行水单自动凑单核销（含乱序补偿）与退汇冲正。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3

from db import check_stage_fault
from fx import FxService
from ledger import LedgerService
from money import (
    ZERO,
    ValidationError,
    fmt_amount,
    fmt_rate,
    quantize_amount,
    to_non_negative_decimal,
)
from orgs import OrgService
from rules import RuleService
from time_utils import now_utc_iso, to_utc_key


def _to_minor_units(d: Decimal, decimals: int) -> int:
    scale = 10 ** int(decimals)
    return int(quantize_amount(d, decimals) * scale)


def _find_subset_sum(items: list[tuple[str, int]], target: int) -> list[str] | None:
    """按申请时间顺序寻找和严格等于 target 的确定性子集。"""
    if target < 0:
        return None
    if target == 0:
        return []
    # 先尝试单笔精确匹配，再尝试前缀匹配，最后 DP/DFS 精确搜索
    for wid, amt in items:
        if amt == target:
            return [wid]

    n = len(items)
    suffix_sum = [0] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_sum[i] = suffix_sum[i + 1] + items[i][1]

    if suffix_sum[0] < target:
        return None

    chosen: list[str] = []

    def dfs(idx: int, rem: int) -> bool:
        if rem == 0:
            return True
        if idx >= n or rem < 0 or rem > suffix_sum[idx]:
            return False
        wid, amt = items[idx]
        if amt <= rem:
            chosen.append(wid)
            if dfs(idx + 1, rem - amt):
                return True
            chosen.pop()
        return dfs(idx + 1, rem)

    if dfs(0, target):
        return chosen
    return None


class TreasuryService:
    def __init__(
        self, orgs: OrgService, rules: RuleService, ledger: LedgerService, fx: FxService
    ) -> None:
        self.orgs = orgs
        self.rules = rules
        self.ledger = ledger
        self.fx = fx

    def _reconcile_withdrawals(
        self,
        conn: sqlite3.Connection,
        withdrawal_rows: list[sqlite3.Row],
        occurred_at: str,
        recorded_at: str,
    ) -> None:
        rec_utc = to_utc_key(recorded_at)
        for w in withdrawal_rows:
            ccy = w["currency"]
            decimals = self.rules.get_currency_decimals(conn, ccy)
            amt = Decimal(w["amount"])
            self.ledger.post_movement(
                conn,
                entity_id=w["entity_id"],
                currency=ccy,
                decimals=decimals,
                movement_type="WITHDRAWAL_RECONCILED",
                withdrawn_delta=amt,
                pending_withdrawal_delta=-amt,
                ref_type="WITHDRAWAL",
                ref_id=w["withdrawal_id"],
                occurred_at=occurred_at,
                recorded_at=recorded_at,
            )
            conn.execute(
                """
                UPDATE withdrawals
                SET status = 'RECONCILED', reconciled_at = ?, reconciled_at_utc = ?
                WHERE withdrawal_id = ?
                """,
                (occurred_at, rec_utc, w["withdrawal_id"]),
            )

    def _try_match_statement(
        self,
        conn: sqlite3.Connection,
        *,
        entity_id: str,
        payout_currency: str,
        target_total: Decimal,
        explicit_wids: list[str],
        paid_at: str,
        recorded_at: str,
    ) -> tuple[str, list[str]]:
        payout_dec = self.rules.get_currency_decimals(conn, payout_currency)
        target_q = quantize_amount(target_total, payout_dec)

        if explicit_wids:
            placeholders = ",".join("?" for _ in explicit_wids)
            w_rows = conn.execute(
                f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders})",
                explicit_wids,
            ).fetchall()
            found_map = {r["withdrawal_id"]: r for r in w_rows}
            if len(found_map) < len(set(explicit_wids)):
                # 部分提现单尚未到达系统，暂存 UNMATCHED 等待后续提现到达补偿
                return "UNMATCHED", []

            ordered_rows = [found_map[wid] for wid in explicit_wids]
            if any(
                r["status"] != "PENDING" or r["payout_currency"] != payout_currency or r["entity_id"] != entity_id
                for r in ordered_rows
            ):
                return "MISMATCH", []

            sum_payout = quantize_amount(sum((Decimal(r["payout_amount"]) for r in ordered_rows), ZERO), payout_dec)
            if sum_payout != target_q:
                return "MISMATCH", []

            self._reconcile_withdrawals(conn, ordered_rows, paid_at, recorded_at)
            return "MATCHED", list(explicit_wids)

        # 未传 withdrawal_ids：在同主体、同打款币种的所有 PENDING 提现单中自动子集凑单
        pending_rows = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_at_utc ASC, seq ASC
            """,
            (entity_id, payout_currency),
        ).fetchall()
        if not pending_rows:
            return "UNMATCHED", []

        items = [(r["withdrawal_id"], _to_minor_units(Decimal(r["payout_amount"]), payout_dec)) for r in pending_rows]
        target_minor = _to_minor_units(target_q, payout_dec)
        matched_ids = _find_subset_sum(items, target_minor)
        if matched_ids is None:
            return "UNMATCHED", []

        row_map = {r["withdrawal_id"]: r for r in pending_rows}
        matched_rows = [row_map[wid] for wid in matched_ids]
        self._reconcile_withdrawals(conn, matched_rows, paid_at, recorded_at)
        return "MATCHED", matched_ids

    def _compensate_unmatched_statements(
        self, conn: sqlite3.Connection, entity_id: str, payout_currency: str, recorded_at: str
    ) -> None:
        unmatched = conn.execute(
            """
            SELECT * FROM bank_statements
            WHERE status = 'UNMATCHED' AND entity_id = ? AND currency = ?
            ORDER BY seq ASC
            """,
            (entity_id, payout_currency),
        ).fetchall()
        for st_row in unmatched:
            explicit_wids = json.loads(st_row["withdrawal_ids_json"])
            new_status, matched_ids = self._try_match_statement(
                conn,
                entity_id=entity_id,
                payout_currency=payout_currency,
                target_total=Decimal(st_row["target_total"]),
                explicit_wids=explicit_wids,
                paid_at=st_row["paid_at"],
                recorded_at=recorded_at,
            )
            if new_status == "MATCHED":
                conn.execute(
                    """
                    UPDATE bank_statements
                    SET status = 'MATCHED', matched_withdrawal_ids_json = ?
                    WHERE bank_txn_id = ?
                    """,
                    (json.dumps(matched_ids, ensure_ascii=False), st_row["bank_txn_id"]),
                )

    def request_withdrawal(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        entity_id = str(payload.get("entity_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
        requested_at = str(payload.get("requested_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not withdrawal_id or not entity_id or not currency:
            return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}

        try:
            amount = to_non_negative_decimal(payload.get("amount"), "amount")
            if amount <= ZERO:
                return 400, {"ok": False, "error": "WITHDRAWAL_AMOUNT_MUST_BE_POSITIVE"}
            req_utc = to_utc_key(requested_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_FIELD", "detail": str(exc)}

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

        decimals = self.rules.get_currency_decimals(conn, currency)
        amount_q = quantize_amount(amount, decimals)

        bal_row = conn.execute(
            """
            SELECT settled_balance, frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
            FROM account_balances
            WHERE entity_id = ? AND currency = ?
            """,
            (entity_id, currency),
        ).fetchone()
        if not bal_row:
            return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE"}

        debt = Decimal(bal_row["debt_balance"])
        if debt > ZERO:
            return 409, {"ok": False, "error": "DEBT_OUTSTANDING"}

        available = max(
            ZERO,
            Decimal(bal_row["settled_balance"])
            - Decimal(bal_row["withdrawn_total"])
            - Decimal(bal_row["pending_withdrawal"])
            - Decimal(bal_row["frozen_balance"]),
        )
        if amount_q > available:
            return 409, {"ok": False, "error": "INSUFFICIENT_AVAILABLE_BALANCE"}

        if payout_currency == currency:
            payout_dec = decimals
            payout_amount_q = amount_q
            eff_rate = Decimal("1")
            spread_bps = 0
        else:
            quote = self.fx.resolve_quote(
                conn, currency, payout_currency, requested_at[:10], as_of_utc=rec_utc
            )
            if not quote:
                return 400, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
            payout_dec = self.rules.get_currency_decimals(conn, payout_currency)
            eff_rate = quote.effective_rate_after_spread
            spread_bps = quote.spread_bps
            payout_amount_q = quantize_amount(amount_q * eff_rate, payout_dec)

        self.ledger.post_movement(
            conn,
            entity_id=entity_id,
            currency=currency,
            decimals=decimals,
            movement_type="WITHDRAWAL_REQUEST",
            pending_withdrawal_delta=amount_q,
            ref_type="WITHDRAWAL",
            ref_id=withdrawal_id,
            occurred_at=requested_at,
            recorded_at=recorded_at,
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        amt_str = fmt_amount(amount_q, decimals)
        payout_str = fmt_amount(payout_amount_q, payout_dec)
        conn.execute(
            """
            INSERT INTO withdrawals(
                withdrawal_id, entity_id, amount, currency,
                payout_currency, payout_amount, fx_rate_used, spread_bps,
                status, requested_at, requested_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
            """,
            (
                withdrawal_id,
                entity_id,
                amt_str,
                currency,
                payout_currency,
                payout_str,
                fmt_rate(eff_rate, 4),
                spread_bps,
                requested_at,
                req_utc,
                recorded_at,
                rec_utc,
            ),
        )

        # 触发乱序先到的未匹配银行水单补偿对账
        self._compensate_unmatched_statements(conn, entity_id, payout_currency, recorded_at)
        final_row = conn.execute(
            "SELECT status FROM withdrawals WHERE withdrawal_id = ?",
            (withdrawal_id,),
        ).fetchone()

        return 200, {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": False,
            "status": final_row["status"],
            "amount": amt_str,
            "currency": currency,
            "payout_currency": payout_currency,
            "payout_amount": payout_str,
        }

    def import_bank_statements(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        batch_id = str(payload.get("batch_id") or "").strip()
        atomic = bool(payload.get("atomic", True))
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()
        statements = payload.get("statements")

        if not batch_id or not isinstance(statements, list):
            return 400, {"ok": False, "error": "INVALID_BANK_STATEMENTS_PAYLOAD"}

        try:
            rec_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        # atomic=true 时先全量校验参数，任何非法明细立即回滚返回 400
        parsed_stmts: list[dict] = []
        for idx, st in enumerate(statements):
            if not isinstance(st, dict):
                if atomic:
                    conn.rollback()
                return 400, {"ok": False, "error": "INVALID_STATEMENT_ITEM", "index": idx}
            btx_id = str(st.get("bank_txn_id") or "").strip()
            entity_id = str(st.get("entity_id") or "").strip()
            currency = str(st.get("currency") or "").strip().upper()
            paid_at = str(st.get("paid_at") or now_utc_iso()).strip()
            if not btx_id or not entity_id or not currency:
                if atomic:
                    conn.rollback()
                return 400, {"ok": False, "error": "MISSING_STATEMENT_FIELDS", "index": idx}
            try:
                paid_amt = to_non_negative_decimal(st.get("paid_amount"), f"statements[{idx}].paid_amount")
                bank_fee = to_non_negative_decimal(st.get("bank_fee", "0"), f"statements[{idx}].bank_fee")
                paid_at_utc = to_utc_key(paid_at)
            except (ValidationError, ValueError) as exc:
                if atomic:
                    conn.rollback()
                return 400, {"ok": False, "error": "INVALID_STATEMENT_AMOUNT", "detail": str(exc)}

            wids_raw = st.get("withdrawal_ids") or []
            wids = [str(w).strip() for w in wids_raw if str(w).strip()]
            parsed_stmts.append(
                {
                    "bank_txn_id": btx_id,
                    "entity_id": entity_id,
                    "currency": currency,
                    "paid_amt": paid_amt,
                    "bank_fee": bank_fee,
                    "paid_at": paid_at,
                    "paid_at_utc": paid_at_utc,
                    "wids": wids,
                }
            )

        results: list[dict] = []
        for idx, ps in enumerate(parsed_stmts):
            existing = conn.execute(
                "SELECT bank_txn_id, status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
                (ps["bank_txn_id"],),
            ).fetchone()
            if existing:
                results.append(
                    {
                        "bank_txn_id": existing["bank_txn_id"],
                        "status": existing["status"],
                        "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"]),
                    }
                )
                continue

            if idx > 0 or len(parsed_stmts) == 1:
                check_stage_fault("FAIL_MID_SETTLEMENT")

            dec = self.rules.get_currency_decimals(conn, ps["currency"])
            paid_q = quantize_amount(ps["paid_amt"], dec)
            fee_q = quantize_amount(ps["bank_fee"], dec)
            target_total = quantize_amount(paid_q + fee_q, dec)

            status, matched_ids = self._try_match_statement(
                conn,
                entity_id=ps["entity_id"],
                payout_currency=ps["currency"],
                target_total=target_total,
                explicit_wids=ps["wids"],
                paid_at=ps["paid_at"],
                recorded_at=recorded_at,
            )

            conn.execute(
                """
                INSERT INTO bank_statements(
                    bank_txn_id, batch_id, entity_id, currency,
                    paid_amount, bank_fee, target_total,
                    paid_at, paid_at_utc, withdrawal_ids_json, matched_withdrawal_ids_json,
                    status, recorded_at, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ps["bank_txn_id"],
                    batch_id,
                    ps["entity_id"],
                    ps["currency"],
                    fmt_amount(paid_q, dec),
                    fmt_amount(fee_q, dec),
                    fmt_amount(target_total, dec),
                    ps["paid_at"],
                    ps["paid_at_utc"],
                    json.dumps(ps["wids"], ensure_ascii=False),
                    json.dumps(matched_ids, ensure_ascii=False),
                    status,
                    recorded_at,
                    rec_utc,
                ),
            )
            results.append(
                {
                    "bank_txn_id": ps["bank_txn_id"],
                    "status": status,
                    "matched_withdrawal_ids": matched_ids,
                }
            )

        return 200, {
            "ok": True,
            "batch_id": batch_id,
            "results": results,
        }

    def process_bank_return(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        return_id = str(payload.get("return_id") or "").strip()
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        reason = payload.get("reason")
        returned_at = str(payload.get("returned_at") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not return_id or not withdrawal_id:
            return 400, {"ok": False, "error": "INVALID_BANK_RETURN_PAYLOAD"}

        try:
            return_fee = to_non_negative_decimal(payload.get("return_fee", "0"), "return_fee")
            ret_utc = to_utc_key(returned_at)
            rec_utc = to_utc_key(recorded_at)
        except (ValidationError, ValueError) as exc:
            return 400, {"ok": False, "error": "INVALID_BANK_RETURN_FIELD", "detail": str(exc)}

        existing_ret = conn.execute(
            "SELECT * FROM bank_returns WHERE return_id = ?",
            (return_id,),
        ).fetchone()
        if existing_ret:
            return 200, {
                "ok": True,
                "return_id": existing_ret["return_id"],
                "withdrawal_id": existing_ret["withdrawal_id"],
                "status": "RETURNED",
                "return_fee": existing_ret["return_fee"],
            }

        w_row = conn.execute(
            "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
            (withdrawal_id,),
        ).fetchone()
        if not w_row:
            return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}

        ccy = w_row["currency"]
        dec = self.rules.get_currency_decimals(conn, ccy)
        fee_q = quantize_amount(return_fee, dec)
        fee_str = fmt_amount(fee_q, dec)
        entity_id = w_row["entity_id"]
        amt = Decimal(w_row["amount"])

        if w_row["status"] == "RETURNED":
            return 200, {
                "ok": True,
                "return_id": return_id,
                "withdrawal_id": withdrawal_id,
                "status": "RETURNED",
                "return_fee": fee_str,
            }

        # 判断实体在总账中的科目（MERCHANT / AGENT / RIDER）
        nodes = self.orgs.load_org_snapshot(conn)
        node = nodes.get(entity_id)
        zero_q = quantize_amount(ZERO, dec)
        merch_delta = zero_q
        agent_delta = zero_q
        rider_delta = zero_q
        merch_id = None
        agent_id = None
        rider_id = None

        if node and node["node_type"] == "MERCHANT":
            merch_id = entity_id
            agent_id = node.get("parent_id")
            merch_delta = -fee_q
        elif node and node["node_type"] == "AGENT":
            agent_id = entity_id
            agent_delta = -fee_q
        else:
            rider_id = entity_id
            _, agent_id, _ = self.orgs.get_rider_info(conn, entity_id)
            rider_delta = -fee_q

        country = self.ledger.infer_country(conn, entity_id=entity_id, currency=ccy)
        self.ledger.record_ledger_entry(
            conn,
            order_id=withdrawal_id,
            entry_type="BANK_RETURN_FEE",
            country=country,
            currency=ccy,
            decimals=dec,
            merchant_id=merch_id,
            agent_id=agent_id,
            rider_id=rider_id,
            merchant_delta=merch_delta,
            platform_delta=zero_q,
            agent_delta=agent_delta,
            rider_delta=rider_delta,
            tax_delta=zero_q,
            customer_cash_delta=-fee_q,
            occurred_at=returned_at,
            recorded_at=recorded_at,
            explanation=f"Bank return fee for {withdrawal_id}: {reason or ''}",
            meta={"return_id": return_id, "withdrawal_id": withdrawal_id},
        )

        check_stage_fault("FAIL_MID_SETTLEMENT")

        # 退回原提现本金并扣除退汇手续费（合并为一个净状态更新或先后更新，自动冲抵欠款）
        if w_row["status"] == "PENDING":
            self.ledger.post_movement(
                conn,
                entity_id=entity_id,
                currency=ccy,
                decimals=dec,
                movement_type="BANK_RETURN",
                pending_withdrawal_delta=-amt,
                settled_delta=-fee_q,
                ref_type="BANK_RETURN",
                ref_id=return_id,
                occurred_at=returned_at,
                recorded_at=recorded_at,
            )
        else:
            self.ledger.post_movement(
                conn,
                entity_id=entity_id,
                currency=ccy,
                decimals=dec,
                movement_type="BANK_RETURN",
                withdrawn_delta=-amt,
                settled_delta=-fee_q,
                ref_type="BANK_RETURN",
                ref_id=return_id,
                occurred_at=returned_at,
                recorded_at=recorded_at,
            )

        conn.execute(
            """
            UPDATE withdrawals
            SET status = 'RETURNED', returned_at = ?, returned_at_utc = ?
            WHERE withdrawal_id = ?
            """,
            (returned_at, ret_utc, withdrawal_id),
        )
        conn.execute(
            """
            INSERT INTO bank_returns(
                return_id, withdrawal_id, return_fee, reason,
                returned_at, returned_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (return_id, withdrawal_id, fee_str, reason, returned_at, ret_utc, recorded_at, rec_utc),
        )
        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "status": "RETURNED",
            "return_fee": fee_str,
        }
