# -*- coding: utf-8 -*-
"""Round 3 提现申请、银行回单对账、自动凑单核销与退汇冲正服务。"""
from __future__ import annotations

from decimal import Decimal
import json

import accounting as acct
from db import DatabaseManager
from fx_service import FxService
from money import (
    ApiError,
    fmt_money,
    now_iso,
    parse_decimal,
    quantize,
)
from org_service import OrgService, maybe_inject_mid_fault, norm_ts, norm_ts_or
from promo_service import decimals_for_currency


class PaymentService:
    def __init__(self, db: DatabaseManager, org: OrgService, fx: FxService) -> None:
        self.db = db
        self.org = org
        self.fx = fx

    def _entity_exists(self, conn, entity_id: str) -> bool:
        if entity_id in (acct.PLATFORM_ENTITY, acct.TAX_ENTITY):
            return True
        if conn.execute("SELECT 1 FROM org_nodes WHERE node_id=?", (entity_id,)).fetchone():
            return True
        if conn.execute("SELECT 1 FROM riders WHERE rider_id=?", (entity_id,)).fetchone():
            return True
        return False

    def _entity_country(self, conn, entity_id: str) -> str | None:
        row = conn.execute(
            "SELECT country FROM org_nodes WHERE node_id=?", (entity_id,)
        ).fetchone()
        if row is not None:
            return row["country"]
        row = conn.execute(
            "SELECT country FROM riders WHERE rider_id=?", (entity_id,)
        ).fetchone()
        return row["country"] if row is not None else None

    # ------------------------------------------------------------------
    # #32 提现申请
    # ------------------------------------------------------------------
    def request_withdrawal(self, payload: dict) -> tuple[int, dict]:
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        entity_id = str(payload.get("entity_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
        if not withdrawal_id or not entity_id or not currency:
            raise ApiError(400, "INVALID_BODY", "withdrawal_id, entity_id, currency are required")
        amount = parse_decimal(payload.get("amount"), "amount")
        if amount <= 0:
            raise ApiError(400, "INVALID_AMOUNT", "amount must be positive")
        requested_at = norm_ts(payload.get("requested_at"), "requested_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM withdrawals WHERE withdrawal_id=?",
                (withdrawal_id,),
            ).fetchone()
            if existing is not None:
                resp = json.loads(existing["response_json"])
                resp["duplicate"] = True
                return 200, resp
            if not self._entity_exists(conn, entity_id):
                raise ApiError(404, "NOT_FOUND", f"entity {entity_id} not found")
            decimals = decimals_for_currency(conn, currency, str(payload.get("amount")))
            payout_dec = decimals_for_currency(conn, payout_currency, str(payload.get("amount")))
            amount_q = quantize(amount, decimals)
            vals = acct.get_account_values(conn, entity_id, currency)
            if vals["debt_balance"] > 0:
                raise ApiError(409, "DEBT_OUTSTANDING", "entity has outstanding debt")
            avail = acct.available_of(vals)
            if amount_q > avail:
                raise ApiError(409, "INSUFFICIENT_AVAILABLE", "amount exceeds available balance")
            fx_used_str = "1.0000"
            if payout_currency == currency:
                payout_amount = amount_q
            else:
                res = self.fx.get_payout_rate(conn, currency, payout_currency, requested_at)
                if res is None:
                    raise ApiError(400, "FX_RATE_NOT_FOUND",
                                   f"no fx rate for {currency}/{payout_currency}")
                eff_rate, raw_rate, spread, _eff_date = res
                payout_amount = quantize(amount_q * eff_rate, payout_dec)
                fx_used_str = fmt_money(eff_rate, 4)
            response = {
                "ok": True,
                "withdrawal_id": withdrawal_id,
                "duplicate": False,
                "status": "PENDING",
                "amount": fmt_money(amount_q, decimals),
                "currency": currency,
                "payout_currency": payout_currency,
                "payout_amount": fmt_money(payout_amount, payout_dec),
            }
            acct.adjust_account(
                conn, entity_id, currency, decimals, event_type="WITHDRAWAL_REQUEST",
                pending_withdrawal_delta=amount_q,
                occurred_at=requested_at, recorded_at=recorded_at,
            )
            country = self._entity_country(conn, entity_id)
            conn.execute(
                "INSERT INTO withdrawals(withdrawal_id,entity_id,country,amount,currency,"
                "currency_decimals,payout_currency,payout_decimals,payout_amount,"
                "fx_rate_used,status,requested_at,recorded_at,response_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    withdrawal_id, entity_id, country, fmt_money(amount_q, decimals),
                    currency, decimals, payout_currency, payout_dec,
                    fmt_money(payout_amount, payout_dec), fx_used_str, "PENDING",
                    requested_at, recorded_at, json.dumps(response, ensure_ascii=False),
                ),
            )
            maybe_inject_mid_fault()
            # 到达后自动尝试核销先前乱序暂存的水单
            self._retry_unmatched_statements(conn, entity_id, payout_currency, recorded_at)
            return 200, response

    def _reconcile_withdrawal(self, conn, wd, *, occurred_at: str, recorded_at: str) -> None:
        amount = parse_decimal(wd["amount"], "amount")
        decimals = int(wd["currency_decimals"])
        acct.adjust_account(
            conn, wd["entity_id"], wd["currency"], decimals,
            event_type="WITHDRAWAL_RECONCILE",
            settled_delta=-amount,
            pending_withdrawal_delta=-amount,
            withdrawn_delta=amount,
            occurred_at=occurred_at, recorded_at=recorded_at,
        )
        conn.execute(
            "UPDATE withdrawals SET status='RECONCILED', reconciled_at=? WHERE withdrawal_id=?",
            (recorded_at, wd["withdrawal_id"]),
        )

    def _statement_target(self, paid_q: Decimal, fee_q: Decimal, decimals: int) -> Decimal:
        return quantize(paid_q + fee_q, decimals)

    def _try_explicit_match(self, conn, stmt_row, statement_ids, entity_id, currency,
                            target) -> tuple[str, list[str]]:
        ids = list(statement_ids)
        if not ids:
            return "UNMATCHED", []
        placeholders = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT * FROM withdrawals WHERE withdrawal_id IN ({placeholders})", ids
        ).fetchall()
        by_id = {r["withdrawal_id"]: r for r in rows}
        if any(i not in by_id for i in ids):
            return "UNMATCHED", []
        # 全部存在：核验状态/币种/金额
        with_rows = [by_id[i] for i in ids]
        if any(w["status"] != "PENDING" for w in with_rows):
            return "MISMATCH", []
        if any(w["entity_id"] != entity_id or w["payout_currency"] != currency for w in with_rows):
            return "MISMATCH", []
        total = sum((parse_decimal(w["payout_amount"], "payout_amount") for w in with_rows),
                    Decimal("0"))
        if quantize(total, int(with_rows[0]["payout_decimals"])) == target:
            for w in with_rows:
                self._reconcile_withdrawal(
                    conn, w, occurred_at=stmt_row["paid_at"] or stmt_row["recorded_at"],
                    recorded_at=stmt_row["recorded_at"])
            return "MATCHED", ids
        return "MISMATCH", []

    def _try_auto_match(self, conn, entity_id, currency, target, target_decimals,
                        occurred_at: str | None = None, recorded_at: str | None = None):
        rows = conn.execute(
            "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? "
            "AND status='PENDING' ORDER BY requested_at ASC, withdrawal_id ASC",
            (entity_id, currency),
        ).fetchall()
        if not rows or target <= 0:
            return "UNMATCHED", []
        sums: dict[Decimal, tuple[int, ...]] = {Decimal("0"): ()}
        for idx, w in enumerate(rows):
            amt = quantize(parse_decimal(w["payout_amount"], "payout_amount"), target_decimals)
            if amt <= 0:
                continue
            new_entries: dict[Decimal, tuple[int, ...]] = {}
            for s, path in list(sums.items()):
                ns = quantize(s + amt, target_decimals)
                if ns not in sums and ns not in new_entries:
                    new_entries[ns] = path + (idx,)
            sums.update(new_entries)
            if target in sums and sums[target]:
                break
        path = sums.get(target)
        if not path:
            return "UNMATCHED", []
        matched = [rows[i] for i in path]
        for w in matched:
            self._reconcile_withdrawal(
                conn, w,
                occurred_at=occurred_at or w["requested_at"],
                recorded_at=recorded_at or w["requested_at"])
        return "MATCHED", [w["withdrawal_id"] for w in matched]

    def _retry_unmatched_statements(self, conn, entity_id: str, currency: str,
                                    recorded_at: str) -> None:
        rows = conn.execute(
            "SELECT * FROM bank_statements WHERE status='UNMATCHED' AND entity_id=? "
            "AND currency=? ORDER BY recorded_at ASC, rowid ASC",
            (entity_id, currency),
        ).fetchall()
        for st in rows:
            decimals = int(st["currency_decimals"])
            paid_q = parse_decimal(st["paid_amount"], "paid_amount")
            fee_q = parse_decimal(st["bank_fee"], "bank_fee")
            target = self._statement_target(paid_q, fee_q, decimals)
            ids = json.loads(st["withdrawal_ids_json"] or "[]")
            if ids:
                status, matched = self._try_explicit_match(
                    conn, st, ids, st["entity_id"], st["currency"], target)
            else:
                status, matched = self._try_auto_match(
                    conn, st["entity_id"], st["currency"], target, decimals,
                    occurred_at=st["paid_at"] or st["recorded_at"],
                    recorded_at=st["recorded_at"])
            if status == "UNMATCHED":
                continue
            result = {
                "bank_txn_id": st["bank_txn_id"],
                "status": status,
                "matched_withdrawal_ids": matched,
            }
            # 对账时间使用水单记录时间，保持确定性
            conn.execute(
                "UPDATE bank_statements SET status=?, matched_withdrawal_ids_json=?, "
                "response_json=? WHERE bank_txn_id=?",
                (status, json.dumps(matched, ensure_ascii=False),
                 json.dumps(result, ensure_ascii=False), st["bank_txn_id"]),
            )

    # ------------------------------------------------------------------
    # #33 银行回单批量对账
    # ------------------------------------------------------------------
    def import_bank_statements(self, payload: dict) -> tuple[int, dict]:
        batch_id = str(payload.get("batch_id") or "").strip()
        if not batch_id:
            raise ApiError(400, "INVALID_BODY", "batch_id is required")
        atomic = bool(payload.get("atomic", True))
        recorded_at = norm_ts_or(payload.get("recorded_at"), now_iso(), "recorded_at")
        statements = payload.get("statements")
        if not isinstance(statements, list):
            raise ApiError(400, "INVALID_BODY", "statements must be list")
        parsed: list[dict] = []
        invalid_error: str | None = None
        seen_txn: set[str] = set()
        for idx, raw in enumerate(statements):
            try:
                if not isinstance(raw, dict):
                    raise ApiError(400, "INVALID_BODY", f"statements[{idx}] must be object")
                txn_id = str(raw.get("bank_txn_id") or "").strip()
                entity_id = str(raw.get("entity_id") or "").strip()
                currency = str(raw.get("currency") or "").strip().upper()
                if not txn_id or not entity_id or not currency:
                    raise ApiError(400, "INVALID_BODY", "bank_txn_id, entity_id, currency required")
                if txn_id in seen_txn:
                    raise ApiError(400, "INVALID_BODY", f"duplicate bank_txn_id {txn_id}")
                seen_txn.add(txn_id)
                paid = parse_decimal(raw.get("paid_amount"), "paid_amount", allow_negative=True)
                fee = parse_decimal(raw.get("bank_fee"), "bank_fee",
                                    allow_negative=True, required=False, default="0")
                if paid < 0 or fee < 0:
                    raise ApiError(400, "INVALID_AMOUNT", "negative paid_amount or bank_fee")
                paid_at_raw = raw.get("paid_at")
                paid_at = norm_ts(paid_at_raw, "paid_at") if paid_at_raw else recorded_at
                wd_ids = raw.get("withdrawal_ids")
                if wd_ids is not None:
                    if not isinstance(wd_ids, list):
                        raise ApiError(400, "INVALID_BODY", "withdrawal_ids must be list or null")
                    wd_ids = [str(x) for x in wd_ids]
                parsed.append({
                    "bank_txn_id": txn_id, "entity_id": entity_id, "currency": currency,
                    "paid": paid, "fee": fee, "paid_at": paid_at,
                    "withdrawal_ids": wd_ids, "raw": raw,
                })
            except ApiError as exc:
                if atomic:
                    invalid_error = exc.detail or exc.code
                    break
                parsed.append({"invalid": True, "idx": idx, "bank_txn_id": str(raw.get("bank_txn_id") or "") if isinstance(raw, dict) else "", "raw": raw})
        if atomic and invalid_error is not None:
            raise ApiError(400, "INVALID_STATEMENT", invalid_error)

        with self.db.transaction() as conn:
            existing_batch = conn.execute(
                "SELECT response_json FROM bank_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            if existing_batch is not None:
                return 200, json.loads(existing_batch["response_json"])
            results: list[dict] = []
            for item in parsed:
                if item.get("invalid"):
                    results.append({
                        "bank_txn_id": item["bank_txn_id"],
                        "status": "MISMATCH",
                        "matched_withdrawal_ids": [],
                    })
                    continue
                txn_id = item["bank_txn_id"]
                same = conn.execute(
                    "SELECT * FROM bank_statements WHERE bank_txn_id=?", (txn_id,)
                ).fetchone()
                if same is not None:
                    results.append({
                        "bank_txn_id": txn_id,
                        "status": same["status"],
                        "matched_withdrawal_ids": json.loads(same["matched_withdrawal_ids_json"] or "[]"),
                    })
                    continue
                decimals = decimals_for_currency(conn, item["currency"], str(item["raw"].get("paid_amount")))
                paid_q = quantize(item["paid"], decimals)
                fee_q = quantize(item["fee"], decimals)
                target = self._statement_target(paid_q, fee_q, decimals)
                wd_ids = item["withdrawal_ids"]
                if wd_ids:
                    status, matched = self._try_explicit_match(
                        conn, {"paid_at": item["paid_at"], "recorded_at": recorded_at},
                        wd_ids, item["entity_id"], item["currency"], target)
                else:
                    status, matched = self._try_auto_match(
                        conn, item["entity_id"], item["currency"], target, decimals,
                        occurred_at=item["paid_at"], recorded_at=recorded_at)
                result = {
                    "bank_txn_id": txn_id,
                    "status": status,
                    "matched_withdrawal_ids": matched,
                }
                results.append(result)
                conn.execute(
                    "INSERT INTO bank_statements(bank_txn_id,batch_id,entity_id,currency,"
                    "currency_decimals,paid_amount,bank_fee,paid_at,withdrawal_ids_json,"
                    "matched_withdrawal_ids_json,status,recorded_at,response_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        txn_id, batch_id, item["entity_id"], item["currency"], decimals,
                        fmt_money(paid_q, decimals), fmt_money(fee_q, decimals),
                        item["paid_at"],
                        json.dumps(wd_ids or [], ensure_ascii=False),
                        json.dumps(matched, ensure_ascii=False), status, recorded_at,
                        json.dumps(result, ensure_ascii=False),
                    ),
                )
                maybe_inject_mid_fault()
            response = {"ok": True, "batch_id": batch_id, "results": results}
            conn.execute(
                "INSERT INTO bank_batches(batch_id,atomic,recorded_at,response_json) "
                "VALUES (?,?,?,?)",
                (batch_id, 1 if atomic else 0, recorded_at,
                 json.dumps(response, ensure_ascii=False)),
            )
            return 200, response

    # ------------------------------------------------------------------
    # #34 银行退汇冲正与退票费入账
    # ------------------------------------------------------------------
    def bank_return(self, payload: dict) -> tuple[int, dict]:
        return_id = str(payload.get("return_id") or "").strip()
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        if not return_id or not withdrawal_id:
            raise ApiError(400, "INVALID_BODY", "return_id and withdrawal_id are required")
        fee_raw = payload.get("return_fee")
        return_fee = parse_decimal(fee_raw, "return_fee", default="0")
        reason = payload.get("reason")
        returned_at = norm_ts_or(payload.get("returned_at"), now_iso(), "returned_at")
        recorded_at = norm_ts_or(payload.get("recorded_at"), returned_at, "recorded_at")
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT response_json FROM bank_returns WHERE return_id=?", (return_id,)
            ).fetchone()
            if existing is not None:
                return 200, json.loads(existing["response_json"])
            wd = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id=?", (withdrawal_id,)
            ).fetchone()
            if wd is None:
                raise ApiError(404, "NOT_FOUND", f"withdrawal {withdrawal_id} not found")
            if wd["status"] == "RETURNED":
                raise ApiError(409, "WITHDRAWAL_ALREADY_RETURNED")
            if wd["status"] not in ("PENDING", "RECONCILED"):
                raise ApiError(409, "INVALID_WITHDRAWAL_STATUS")
            entity_id = wd["entity_id"]
            currency = wd["currency"]
            decimals = int(wd["currency_decimals"])
            amount = parse_decimal(wd["amount"], "amount")
            if wd["status"] == "PENDING":
                acct.adjust_account(
                    conn, entity_id, currency, decimals, event_type="BANK_RETURN",
                    pending_withdrawal_delta=-amount,
                    occurred_at=returned_at, recorded_at=recorded_at,
                )
            else:
                acct.adjust_account(
                    conn, entity_id, currency, decimals, event_type="BANK_RETURN",
                    settled_delta=amount, withdrawn_delta=-amount,
                    occurred_at=returned_at, recorded_at=recorded_at,
                )
            conn.execute(
                "UPDATE withdrawals SET status='RETURNED', returned_at=? WHERE withdrawal_id=?",
                (recorded_at, withdrawal_id),
            )
            # 先以退回本金优先冲抵已有欠款
            acct.auto_offset_debt(
                conn, entity_id, currency, decimals, event_type="DEBT_OFFSET",
                occurred_at=returned_at, recorded_at=recorded_at,
            )
            fee_q = quantize(return_fee, decimals)
            acct.debit_settled(
                conn, entity_id, currency, decimals, fee_q,
                event_type="BANK_RETURN_FEE", occurred_at=returned_at,
                recorded_at=recorded_at,
            )
            # 确定主体在总账中的科目归属
            merchant_id = agent_id = rider_id = None
            platform_delta = tax_delta = Decimal("0")
            node = conn.execute(
                "SELECT node_type FROM org_nodes WHERE node_id=?", (entity_id,)
            ).fetchone()
            if conn.execute("SELECT 1 FROM riders WHERE rider_id=?", (entity_id,)).fetchone():
                rider_id = entity_id
                role_delta = ("rider", -fee_q)
            elif node is not None and node["node_type"] == "AGENT":
                agent_id = entity_id
                role_delta = ("agent", -fee_q)
            elif node is not None and node["node_type"] in ("MERCHANT", "STORE"):
                merchant_id = entity_id
                role_delta = ("merchant", -fee_q)
            elif entity_id == acct.PLATFORM_ENTITY:
                role_delta = ("platform", -fee_q)
                platform_delta = -fee_q
            elif entity_id == acct.TAX_ENTITY:
                role_delta = ("tax", -fee_q)
                tax_delta = -fee_q
            else:
                merchant_id = entity_id
                role_delta = ("merchant", -fee_q)
            merchant_delta = -fee_q if role_delta[0] == "merchant" else Decimal("0")
            agent_delta = -fee_q if role_delta[0] == "agent" else Decimal("0")
            rider_delta = -fee_q if role_delta[0] == "rider" else Decimal("0")
            acct.insert_ledger_entry(
                conn,
                order_id="",
                entry_type="BANK_RETURN_FEE",
                country=wd["country"],
                currency=currency,
                decimals=decimals,
                merchant_id=merchant_id,
                agent_id=agent_id,
                rider_id=rider_id,
                merchant_delta=merchant_delta,
                platform_delta=platform_delta,
                agent_delta=agent_delta,
                rider_delta=rider_delta,
                tax_delta=tax_delta,
                customer_cash_delta=-fee_q,
                occurred_at=returned_at,
                recorded_at=recorded_at,
                explanation=f"Bank return fee: {reason or ''}".strip(),
                source_type="BANK_RETURN",
                source_id=return_id,
            )
            maybe_inject_mid_fault()
            response = {
                "ok": True,
                "return_id": return_id,
                "withdrawal_id": withdrawal_id,
                "status": "RETURNED",
                "return_fee": fmt_money(fee_q, decimals),
            }
            conn.execute(
                "INSERT INTO bank_returns(return_id,withdrawal_id,return_fee,currency,"
                "currency_decimals,reason,returned_at,recorded_at,response_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (return_id, withdrawal_id, fmt_money(fee_q, decimals), currency,
                 decimals, None if reason is None else str(reason), returned_at,
                 recorded_at, json.dumps(response, ensure_ascii=False)),
            )
            return 200, response

    # 工具：供回单重试时使用显式匹配逻辑（返回 paid_at 等）
    def _try_auto_match_with_times(self, conn, entity_id, currency, target, decimals,
                                   recorded_at):
        status, matched = self._try_auto_match(conn, entity_id, currency, target, decimals)
        if status == "MATCHED":
            # 调整对账时间为水单 recorded_at
            for wid in matched:
                conn.execute(
                    "UPDATE withdrawals SET reconciled_at=? WHERE withdrawal_id=?",
                    (recorded_at, wid),
                )
        return status, matched
