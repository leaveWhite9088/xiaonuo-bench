# -*- coding: utf-8 -*-
"""银行对账域服务（#33–#34）：水单容差核销/确定性凑单/乱序补偿池与退汇冲正。

铁律：银行侧实际划扣 = paid_amount + bank_fee；凑单按申请时间确定性顺序做精确子集和；
退汇本金回 settled 池、退票费由主体承担（不足穿仓入 debt），并写 BANK_RETURN_FEE 总账分录。
"""
from __future__ import annotations

import json
from decimal import Decimal

from db import DatabaseManager, check_stage_fault
from errors import bad_request, not_found
from money import ZERO, dec_str, fmt, parse_dec
import ledger


def _deterministic_subset(targets: list[tuple[str, Decimal]], goal: Decimal) -> list[str] | None:
    """按确定性顺序寻找 sum == goal 的首个子集（DFS + 剪枝，输入已按 (requested_at, id) 排序）。"""
    n = len(targets)
    suffix = [ZERO] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix[i] = suffix[i + 1] + targets[i][1]

    picked: list[str] = []

    def dfs(i: int, remaining: Decimal) -> bool:
        if remaining == 0:
            return True
        if i >= n or remaining < 0 or suffix[i] < remaining:
            return False
        wid, amt = targets[i]
        picked.append(wid)
        if dfs(i + 1, remaining - amt):
            return True
        picked.pop()
        return dfs(i + 1, remaining)

    return picked if dfs(0, goal) else None


def _reconcile_withdrawals(conn, withdrawal_ids: list[str], recorded_at) -> None:
    for wid in withdrawal_ids:
        row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
        if row is None or row["status"] != "PENDING":
            continue
        amount = parse_dec(row["amount"], "amount")
        ledger.bump_account(conn, row["entity_id"], row["currency"], "pending_withdrawal", -amount,
                            ref_kind="RECONCILE", ref_id=wid, recorded_at=recorded_at)
        ledger.bump_account(conn, row["entity_id"], row["currency"], "withdrawn", amount,
                            ref_kind="RECONCILE", ref_id=wid, recorded_at=recorded_at)
        conn.execute("UPDATE withdrawals SET status = 'RECONCILED' WHERE withdrawal_id = ?", (wid,))


def try_match_unmatched(conn, entity_id: str, currency: str, recorded_at) -> None:
    """乱序补偿：新提现单到达后，重试该主体同打款币种所有 UNMATCHED 水单的自动凑单。"""
    rows = conn.execute(
        """SELECT * FROM bank_statements
           WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
           AND (withdrawal_ids_json IS NULL OR withdrawal_ids_json IN ('null', '[]'))
           ORDER BY rowid""",
        (entity_id, currency),
    ).fetchall()
    for st in rows:
        target = parse_dec(st["paid_amount"], "paid") + parse_dec(st["bank_fee"], "fee")
        pendings = conn.execute(
            """SELECT withdrawal_id, payout_amount, requested_at FROM withdrawals
               WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
               ORDER BY requested_at, withdrawal_id""",
            (entity_id, currency),
        ).fetchall()
        targets = [(r["withdrawal_id"], parse_dec(r["payout_amount"], "p")) for r in pendings]
        hit = _deterministic_subset(targets, target)
        if hit:
            _reconcile_withdrawals(conn, hit, recorded_at)
            conn.execute(
                "UPDATE bank_statements SET status = 'MATCHED', matched_ids_json = ? WHERE bank_txn_id = ?",
                (json.dumps(hit), st["bank_txn_id"]),
            )


class ReconService:
    def __init__(self, dbm: DatabaseManager, org) -> None:
        self.dbm = dbm
        self.org = org

    # ---------------- #33 批量导入银行回单核销对账 ----------------
    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        batch_id = payload.get("batch_id")
        atomic = bool(payload.get("atomic", False))
        recorded_at = payload.get("recorded_at")
        statements = payload.get("statements")
        if not batch_id:
            raise bad_request("MISSING_FIELD", "missing field: batch_id")
        if not isinstance(statements, list) or not statements:
            raise bad_request("INVALID_STATEMENTS", "statements must be a non-empty array")

        # 预校验（atomic 模式下任一非法整批 400）
        for st in statements:
            try:
                if parse_dec(st.get("paid_amount", "0"), "paid_amount") < 0:
                    raise ValueError("paid_amount must be >= 0")
                if parse_dec(st.get("bank_fee", "0") or "0", "bank_fee") < 0:
                    raise ValueError("bank_fee must be >= 0")
                if not st.get("bank_txn_id") or not st.get("entity_id") or not st.get("currency"):
                    raise ValueError("bank_txn_id/entity_id/currency are required")
            except (ValueError, ArithmeticError) as e:
                if atomic:
                    raise bad_request("INVALID_STATEMENT", str(e))

        results = []
        with self.dbm.transaction() as conn:
            for st in statements:
                txn_id = str(st["bank_txn_id"])
                existing = conn.execute(
                    "SELECT status, matched_ids_json FROM bank_statements WHERE bank_txn_id = ?",
                    (txn_id,),
                ).fetchone()
                if existing is not None:
                    results.append({"bank_txn_id": txn_id, "status": existing["status"],
                                    "matched_withdrawal_ids": json.loads(existing["matched_ids_json"] or "[]")})
                    continue
                results.append(self._process_statement(conn, batch_id, st, recorded_at))
        return 200, {"ok": True, "batch_id": str(batch_id), "results": results}

    def _process_statement(self, conn, batch_id: str, st: dict, recorded_at) -> dict:
        txn_id = str(st["bank_txn_id"])
        entity_id = str(st["entity_id"])
        currency = str(st["currency"])
        paid = parse_dec(st.get("paid_amount", "0"), "paid_amount")
        fee = parse_dec(st.get("bank_fee") or "0", "bank_fee")
        target = paid + fee
        withdrawal_ids = st.get("withdrawal_ids")
        check_stage_fault("FAIL_MID_RECONCILE")

        if withdrawal_ids:
            rows = [conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                    for wid in withdrawal_ids]
            if any(r is None for r in rows):
                self._store_statement(conn, batch_id, st, "UNMATCHED", [])
                return {"bank_txn_id": txn_id, "status": "UNMATCHED", "matched_withdrawal_ids": []}
            if any(r["status"] != "PENDING" for r in rows):
                self._store_statement(conn, batch_id, st, "MISMATCH", [])
                return {"bank_txn_id": txn_id, "status": "MISMATCH", "matched_withdrawal_ids": []}
            total = sum((parse_dec(r["payout_amount"], "p") for r in rows), ZERO)
            if total != target:
                self._store_statement(conn, batch_id, st, "MISMATCH", [])
                return {"bank_txn_id": txn_id, "status": "MISMATCH", "matched_withdrawal_ids": []}
            ids = [r["withdrawal_id"] for r in rows]
            _reconcile_withdrawals(conn, ids, recorded_at)
            self._store_statement(conn, batch_id, st, "MATCHED", ids)
            return {"bank_txn_id": txn_id, "status": "MATCHED", "matched_withdrawal_ids": ids}

        # 未指定提现单号：同主体同打款币种 PENDING 单确定性子集凑单
        pendings = conn.execute(
            """SELECT withdrawal_id, payout_amount, requested_at FROM withdrawals
               WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
               ORDER BY requested_at, withdrawal_id""",
            (entity_id, currency),
        ).fetchall()
        targets = [(r["withdrawal_id"], parse_dec(r["payout_amount"], "p")) for r in pendings]
        hit = _deterministic_subset(targets, target)
        if hit:
            _reconcile_withdrawals(conn, hit, recorded_at)
            self._store_statement(conn, batch_id, st, "MATCHED", hit)
            return {"bank_txn_id": txn_id, "status": "MATCHED", "matched_withdrawal_ids": hit}
        self._store_statement(conn, batch_id, st, "UNMATCHED", [])
        return {"bank_txn_id": txn_id, "status": "UNMATCHED", "matched_withdrawal_ids": []}

    @staticmethod
    def _store_statement(conn, batch_id: str, st: dict, status: str, matched: list[str]) -> None:
        conn.execute(
            """INSERT INTO bank_statements
               (bank_txn_id, batch_id, entity_id, currency, paid_amount, bank_fee, paid_at,
                withdrawal_ids_json, status, matched_ids_json, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (str(st["bank_txn_id"]), batch_id, str(st["entity_id"]), str(st["currency"]),
             str(st.get("paid_amount", "0")), str(st.get("bank_fee") or "0"),
             st.get("paid_at"),
             json.dumps(st.get("withdrawal_ids")) if st.get("withdrawal_ids") is not None else None,
             status, json.dumps(matched), st.get("recorded_at") or st.get("paid_at")),
        )

    # ---------------- #34 银行退汇冲正与退票费入账 ----------------
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return_id = payload.get("return_id")
        withdrawal_id = payload.get("withdrawal_id")
        returned_at = payload.get("returned_at")
        recorded_at = payload.get("recorded_at")
        if not return_id or not withdrawal_id:
            raise bad_request("MISSING_FIELD", "return_id and withdrawal_id are required")
        try:
            fee = parse_dec(payload.get("return_fee", "0"), "return_fee")
            if fee < 0:
                raise ValueError("return_fee must be >= 0")
        except (ValueError, ArithmeticError) as e:
            raise bad_request("INVALID_AMOUNT", str(e))

        with self.dbm.transaction() as conn:
            existing = conn.execute(
                "SELECT result_json FROM processed_events WHERE event_id = ?", (str(return_id),)
            ).fetchone()
            if existing is not None:
                body = json.loads(existing["result_json"])
                body["duplicate"] = True
                return 200, body

            wd = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id = ?", (str(withdrawal_id),)
            ).fetchone()
            if wd is None:
                raise not_found("WITHDRAWAL_NOT_FOUND")
            if wd["status"] == "RETURNED":
                raise bad_request("ALREADY_RETURNED", "withdrawal already returned")

            entity_id = wd["entity_id"]
            currency = wd["currency"]
            amount = parse_dec(wd["amount"], "amount")
            check_stage_fault("FAIL_MID_BANK_RETURN")

            country = self._country_of(conn, entity_id)
            if wd["status"] == "PENDING":
                ledger.bump_account(conn, entity_id, currency, "pending_withdrawal", -amount,
                                    ref_kind="BANK_RETURN", ref_id=str(return_id), recorded_at=recorded_at)
            else:  # RECONCILED：本金已入 withdrawn，冲回
                ledger.bump_account(conn, entity_id, currency, "withdrawn", -amount,
                                    ref_kind="BANK_RETURN", ref_id=str(return_id), recorded_at=recorded_at)
            # 本金回 settled 池（自动优先冲抵欠款）
            ledger.credit_settled(conn, entity_id, currency, amount,
                                  ref_kind="BANK_RETURN", ref_id=str(return_id), recorded_at=recorded_at)
            conn.execute("UPDATE withdrawals SET status = 'RETURNED' WHERE withdrawal_id = ?",
                         (str(withdrawal_id),))

            # 退票费：主体承担（不足穿仓入 debt），写 BANK_RETURN_FEE 总账分录
            if fee > 0:
                ledger.take_from_entity(conn, entity_id, currency, fee,
                                        ref_kind="BANK_RETURN_FEE", ref_id=str(return_id),
                                        recorded_at=recorded_at)
                ledger.append_entry(
                    conn, order_id=str(withdrawal_id), entry_type="BANK_RETURN_FEE",
                    period=(returned_at or recorded_at or "")[:7], currency=currency,
                    merchant_id=entity_id if self._is_merchant(conn, entity_id) else None,
                    agent_id=entity_id if self._is_agent(conn, entity_id) else None,
                    rider_id=entity_id if not self._is_merchant(conn, entity_id)
                    and not self._is_agent(conn, entity_id) else None,
                    deltas={"merchant": -fee if self._is_merchant(conn, entity_id) else ZERO,
                            "platform": ZERO, "agent": -fee if self._is_agent(conn, entity_id) else ZERO,
                            "rider": -fee if not self._is_merchant(conn, entity_id)
                            and not self._is_agent(conn, entity_id) else ZERO, "tax": ZERO},
                    customer_cash=-fee, occurred_at=returned_at, recorded_at=recorded_at,
                    explanation=f"Bank return fee ({payload.get('reason') or 'RETURNED'})",
                    country=country,
                )
            result = {"ok": True, "return_id": str(return_id), "withdrawal_id": str(withdrawal_id),
                      "status": "RETURNED", "return_fee": fmt(fee, 2)}
            conn.execute(
                """INSERT INTO processed_events(event_id, kind, order_id, result_json, recorded_at)
                   VALUES (?, 'BANK_RETURN', NULL, ?, ?)""",
                (str(return_id), json.dumps(result, ensure_ascii=False), recorded_at),
            )
        return 200, result

    def _country_of(self, conn, entity_id: str) -> str | None:
        state = self.org.node_state(conn, entity_id)
        return state["country"] if state else None

    def _is_merchant(self, conn, entity_id: str) -> bool:
        state = self.org.node_state(conn, entity_id)
        return state is not None and state["node_type"] == "MERCHANT"

    def _is_agent(self, conn, entity_id: str) -> bool:
        state = self.org.node_state(conn, entity_id)
        return state is not None and state["node_type"] == "AGENT"
