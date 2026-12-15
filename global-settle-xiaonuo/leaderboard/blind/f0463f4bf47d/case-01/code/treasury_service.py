# -*- coding: utf-8 -*-
"""门店双模式并购过户、跨币种提现风控、银行回单自动凑单核销、退汇入账、封账路由、年度返点重算与全量审计快照服务（#31–#38）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any

from account_service import AccountService
from db import DatabaseManager, get_actor_id
from org_service import OrgRuleService, VALID_TRANSFER_MODES
from settlement_engine import compute_progressive_commission
from utils import (
    extract_period,
    fmt_amt,
    fmt_rate,
    iso_le,
    maybe_trigger_named_fault,
    parse_iso_dt,
    quantize_amt,
    to_dec,
)


class TreasuryAuditService:
    def __init__(
        self,
        db: DatabaseManager,
        org_service: OrgRuleService,
        account_service: AccountService,
    ) -> None:
        self.db = db
        self.org_service = org_service
        self.account_service = account_service

    # -------------------- #31 门店所有权并购过户 --------------------
    def transfer_store(self, store_id: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        transfer_id = str(payload.get("transfer_id") or "").strip()
        new_merchant_id = str(payload.get("new_merchant_id") or "").strip()
        transfer_mode = str(payload.get("transfer_mode") or "").strip().upper()
        effective_from = str(payload.get("effective_from") or "").strip()
        recorded_at = str(payload.get("recorded_at") or effective_from).strip()

        if (
            not store_id
            or not transfer_id
            or not new_merchant_id
            or transfer_mode not in VALID_TRANSFER_MODES
            or not effective_from
        ):
            return 400, {"ok": False, "error": "INVALID_STORE_TRANSFER_PAYLOAD"}
        try:
            parse_iso_dt(effective_from)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT store_id, new_merchant_id, transfer_mode FROM store_transfers WHERE transfer_id = ?",
                (transfer_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "transfer_id": transfer_id,
                    "store_id": existing["store_id"],
                    "new_merchant_id": existing["new_merchant_id"],
                    "transfer_mode": existing["transfer_mode"],
                }

            old_m, old_a, country = self.org_service.get_store_attribution(conn, store_id, at_time=effective_from)
            if not country:
                return 404, {"ok": False, "error": "STORE_NOT_FOUND"}

            org_map = self.org_service.resolve_org_map(conn)
            new_m_node = org_map.get(new_merchant_id)
            if not new_m_node or new_m_node.get("node_type") != "MERCHANT":
                return 404, {"ok": False, "error": "NEW_MERCHANT_NOT_FOUND"}
            new_a = new_m_node.get("parent_id")

            # 1) 插入组织变更记录，自 effective_from 起将该门店挂载至新商家名下
            conn.execute(
                """
                INSERT OR IGNORE INTO org_changes (
                    change_id, node_id, node_type, parent_id, country,
                    effective_from, recorded_at, metadata_json
                ) VALUES (?, ?, 'STORE', ?, ?, ?, ?, ?)
                """,
                (
                    f"TRF_ORG_{transfer_id}",
                    store_id,
                    new_merchant_id,
                    country,
                    effective_from,
                    recorded_at,
                    json.dumps({"transfer_id": transfer_id, "transfer_mode": transfer_mode}, ensure_ascii=False),
                ),
            )

            # 2) 记录过户协议模式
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
                    old_m,
                    old_a,
                    new_merchant_id,
                    new_a,
                    transfer_mode,
                    effective_from,
                    recorded_at,
                ),
            )

            # 3) 若为 ASSUME_LIABILITIES 承债收购模式，将该门店未释放的在途订单担保款划转至新商家
            if transfer_mode == "ASSUME_LIABILITIES":
                self.account_service.transfer_pending_lots_for_store(
                    conn=conn,
                    store_id=store_id,
                    new_merchant_id=new_merchant_id,
                    transfer_id=transfer_id,
                    effective_from=effective_from,
                    recorded_at=recorded_at,
                )

            maybe_trigger_named_fault("STORE_TRANSFER")

        return 200, {
            "ok": True,
            "transfer_id": transfer_id,
            "store_id": store_id,
            "new_merchant_id": new_merchant_id,
            "transfer_mode": transfer_mode,
        }

    # -------------------- #32 发起账户资金提现申请 --------------------
    def request_withdrawal(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        entity_id = str(payload.get("entity_id") or "").strip()
        currency = str(payload.get("currency") or "").strip().upper()
        payout_currency = str(payload.get("payout_currency") or currency).strip().upper()
        requested_at = str(payload.get("requested_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or requested_at).strip()

        if not withdrawal_id or not entity_id or not currency or not requested_at:
            return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_PAYLOAD"}
        try:
            parse_iso_dt(requested_at)
            parse_iso_dt(recorded_at)
            amt = to_dec(payload.get("amount"))
            if amt is None or amt <= Decimal("0"):
                return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_AMOUNT"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_WITHDRAWAL_FIELDS"}

        with self.db.transaction(immediate=True) as conn:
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

            decimals = self.org_service.get_currency_decimals(conn, currency)
            payout_decimals = self.org_service.get_currency_decimals(conn, payout_currency)
            amt_q = quantize_amt(amt, decimals)

            if payout_currency == currency:
                payout_amt_q = quantize_amt(amt_q, payout_decimals)
                fx_applied = "1.0000"
            else:
                quote = self.org_service.lookup_fx_quote_in_db(
                    conn, currency, payout_currency, requested_at[:10]
                )
                if not quote:
                    return 409, {"ok": False, "error": "FX_RATE_NOT_FOUND"}
                eff_rate = to_dec(quote["effective_rate_after_spread"]) or Decimal("1")
                payout_amt_q = quantize_amt(amt_q * eff_rate, payout_decimals)
                fx_applied = fmt_rate(eff_rate, 4)

            ok_acc, err_acc = self.account_service.request_withdrawal_in_account(
                conn=conn,
                entity_id=entity_id,
                currency=currency,
                decimals=decimals,
                amount=amt_q,
                withdrawal_id=withdrawal_id,
                requested_at=requested_at,
                recorded_at=recorded_at,
            )
            if not ok_acc:
                return 409, {"ok": False, "error": err_acc}

            conn.execute(
                """
                INSERT INTO withdrawals (
                    withdrawal_id, entity_id, amount, currency,
                    payout_currency, payout_amount, fx_rate_applied,
                    status, requested_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                """,
                (
                    withdrawal_id,
                    entity_id,
                    fmt_amt(amt_q, decimals),
                    currency,
                    payout_currency,
                    fmt_amt(payout_amt_q, payout_decimals),
                    fx_applied,
                    requested_at,
                    recorded_at,
                ),
            )

            # 检查是否有乱序先到的 UNMATCHED 银行回单可与当前新提现单自动配平核销
            self._retry_unmatched_bank_statements(conn, entity_id, payout_currency, recorded_at)

            final_row = conn.execute(
                "SELECT status FROM withdrawals WHERE withdrawal_id = ?",
                (withdrawal_id,),
            ).fetchone()
            final_status = final_row["status"] if final_row else "PENDING"

            maybe_trigger_named_fault("WITHDRAWAL_REQUEST")

        return 200, {
            "ok": True,
            "withdrawal_id": withdrawal_id,
            "duplicate": False,
            "status": final_status,
            "amount": fmt_amt(amt_q, decimals),
            "currency": currency,
            "payout_currency": payout_currency,
            "payout_amount": fmt_amt(payout_amt_q, payout_decimals),
        }

    # -------------------- #33 批量导入银行回单核销对账 --------------------
    def reconcile_bank_statements(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        batch_id = str(payload.get("batch_id") or "").strip()
        atomic = bool(payload.get("atomic", True))
        recorded_at = str(payload.get("recorded_at") or "").strip()
        statements = payload.get("statements")

        if not batch_id or not recorded_at or not isinstance(statements, list):
            return 400, {"ok": False, "error": "INVALID_BANK_STATEMENTS_PAYLOAD"}
        try:
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_RECORDED_AT"}

        # 预校验单据合法性
        for st_item in statements:
            valid_item = True
            if not isinstance(st_item, dict):
                valid_item = False
            else:
                b_id = str(st_item.get("bank_txn_id") or "").strip()
                e_id = str(st_item.get("entity_id") or "").strip()
                ccy = str(st_item.get("currency") or "").strip()
                p_at = str(st_item.get("paid_at") or "").strip()
                if not b_id or not e_id or not ccy or not p_at:
                    valid_item = False
                else:
                    try:
                        parse_iso_dt(p_at)
                        pa = to_dec(st_item.get("paid_amount"))
                        bf = to_dec(st_item.get("bank_fee", "0.00"))
                        if pa is None or pa <= Decimal("0") or bf is None or bf < Decimal("0"):
                            valid_item = False
                    except Exception:
                        valid_item = False
            if not valid_item and atomic:
                return 400, {"ok": False, "error": "INVALID_STATEMENT_IN_ATOMIC_BATCH"}

        results: list[dict[str, Any]] = []
        with self.db.transaction(immediate=True) as conn:
            for idx, st_item in enumerate(statements):
                if not isinstance(st_item, dict):
                    continue
                b_id = str(st_item.get("bank_txn_id") or "").strip()
                e_id = str(st_item.get("entity_id") or "").strip()
                ccy = str(st_item.get("currency") or "").strip().upper()
                p_at = str(st_item.get("paid_at") or recorded_at).strip()
                try:
                    pa = to_dec(st_item.get("paid_amount"))
                    bf = to_dec(st_item.get("bank_fee", "0.00"))
                    if not b_id or not e_id or not ccy or pa is None or pa <= Decimal("0") or bf is None or bf < Decimal("0"):
                        if atomic:
                            raise ValueError("Invalid bank statement item")
                        results.append({"bank_txn_id": b_id, "status": "MISMATCH", "matched_withdrawal_ids": []})
                        continue
                except Exception:
                    if atomic:
                        raise
                    results.append({"bank_txn_id": b_id, "status": "MISMATCH", "matched_withdrawal_ids": []})
                    continue

                res = self._process_single_bank_statement_in_tx(
                    conn=conn,
                    batch_id=batch_id,
                    bank_txn_id=b_id,
                    entity_id=e_id,
                    currency=ccy,
                    paid_amount_raw=pa,
                    bank_fee_raw=bf,
                    paid_at=p_at,
                    recorded_at=recorded_at,
                    withdrawal_ids_in=st_item.get("withdrawal_ids"),
                )
                results.append(res)
                if idx == 0:
                    maybe_trigger_named_fault("BANK_STATEMENTS")

        return 200, {
            "ok": True,
            "batch_id": batch_id,
            "results": results,
        }

    def _process_single_bank_statement_in_tx(
        self,
        conn: sqlite3.Connection,
        batch_id: str,
        bank_txn_id: str,
        entity_id: str,
        currency: str,
        paid_amount_raw: Decimal,
        bank_fee_raw: Decimal,
        paid_at: str,
        recorded_at: str,
        withdrawal_ids_in: list[str] | None,
    ) -> dict[str, Any]:
        existing = conn.execute(
            "SELECT status, matched_withdrawal_ids_json FROM bank_statements WHERE bank_txn_id = ?",
            (bank_txn_id,),
        ).fetchone()
        if existing and existing["status"] == "MATCHED":
            return {
                "bank_txn_id": bank_txn_id,
                "status": existing["status"],
                "matched_withdrawal_ids": json.loads(existing["matched_withdrawal_ids_json"] or "[]"),
            }

        decimals = self.org_service.get_currency_decimals(conn, currency)
        paid_q = quantize_amt(paid_amount_raw, decimals)
        fee_q = quantize_amt(bank_fee_raw, decimals)
        target_gross = quantize_amt(paid_q + fee_q, decimals)

        explicit_ids = [str(x).strip() for x in (withdrawal_ids_in or []) if str(x).strip()]
        has_explicit = 1 if len(explicit_ids) > 0 else 0

        status, matched_ids = self._attempt_match_bank_statement(
            conn=conn,
            bank_txn_id=bank_txn_id,
            entity_id=entity_id,
            currency=currency,
            decimals=decimals,
            target_gross=target_gross,
            explicit_ids=explicit_ids if has_explicit else None,
            paid_at=paid_at,
            recorded_at=recorded_at,
        )

        if existing:
            conn.execute(
                """
                UPDATE bank_statements SET
                    status = ?,
                    matched_withdrawal_ids_json = ?,
                    matched_recorded_at = ?
                WHERE bank_txn_id = ?
                """,
                (
                    status,
                    json.dumps(matched_ids, ensure_ascii=False),
                    recorded_at if status == "MATCHED" else None,
                    bank_txn_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO bank_statements (
                    bank_txn_id, batch_id, entity_id, currency,
                    paid_amount, bank_fee, paid_at, recorded_at,
                    requested_withdrawal_ids_json, has_explicit_withdrawal_ids,
                    matched_withdrawal_ids_json, status, matched_recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bank_txn_id,
                    batch_id,
                    entity_id,
                    currency,
                    fmt_amt(paid_q, decimals),
                    fmt_amt(fee_q, decimals),
                    paid_at,
                    recorded_at,
                    json.dumps(explicit_ids, ensure_ascii=False),
                    has_explicit,
                    json.dumps(matched_ids, ensure_ascii=False),
                    status,
                    recorded_at if status == "MATCHED" else None,
                ),
            )

        return {
            "bank_txn_id": bank_txn_id,
            "status": status,
            "matched_withdrawal_ids": matched_ids,
        }

    def _attempt_match_bank_statement(
        self,
        conn: sqlite3.Connection,
        bank_txn_id: str,
        entity_id: str,
        currency: str,
        decimals: int,
        target_gross: Decimal,
        explicit_ids: list[str] | None,
        paid_at: str,
        recorded_at: str,
    ) -> tuple[str, list[str]]:
        zero = quantize_amt(Decimal("0"), decimals)

        if explicit_ids is not None:
            w_rows = []
            for wid in explicit_ids:
                row = conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id = ?", (wid,)).fetchone()
                if not row:
                    # 存在尚未到达系统的提现单 -> 暂存为 UNMATCHED
                    return "UNMATCHED", []
                w_rows.append(dict(row))

            for w in w_rows:
                if (
                    w["status"] != "PENDING"
                    or w["entity_id"] != entity_id
                    or w["payout_currency"] != currency
                ):
                    return "MISMATCH", []

            sum_payout = sum((quantize_amt(to_dec(w["payout_amount"]) or zero, decimals) for w in w_rows), zero)
            if quantize_amt(sum_payout, decimals) != target_gross:
                return "MISMATCH", []

            self._finalize_matched_withdrawals(conn, w_rows, bank_txn_id, paid_at, recorded_at)
            return "MATCHED", explicit_ids

        # 未指定 withdrawal_ids：按申请时间确定性顺序搜索子集满足 sum(payout_amount) == target_gross
        pend_rows = conn.execute(
            """
            SELECT * FROM withdrawals
            WHERE entity_id = ? AND payout_currency = ? AND status = 'PENDING'
            ORDER BY requested_at ASC, recorded_at ASC, seq_id ASC
            """,
            (entity_id, currency),
        ).fetchall()
        candidates = [dict(r) for r in pend_rows]
        if not candidates:
            return "UNMATCHED", []

        amounts = [quantize_amt(to_dec(c["payout_amount"]) or zero, decimals) for c in candidates]
        n = len(candidates)

        matched_indices: list[int] | None = None

        def dfs(idx: int, cur_sum: Decimal, chosen: list[int]) -> bool:
            nonlocal matched_indices
            if cur_sum == target_gross and chosen:
                matched_indices = list(chosen)
                return True
            if cur_sum > target_gross or idx >= n:
                return False
            # 优先选择较早的提现单
            chosen.append(idx)
            if dfs(idx + 1, quantize_amt(cur_sum + amounts[idx], decimals), chosen):
                return True
            chosen.pop()
            if dfs(idx + 1, cur_sum, chosen):
                return True
            return False

        if dfs(0, zero, []) and matched_indices is not None:
            matched_w = [candidates[i] for i in matched_indices]
            matched_ids = [w["withdrawal_id"] for w in matched_w]
            self._finalize_matched_withdrawals(conn, matched_w, bank_txn_id, paid_at, recorded_at)
            return "MATCHED", matched_ids

        return "UNMATCHED", []

    def _finalize_matched_withdrawals(
        self,
        conn: sqlite3.Connection,
        w_rows: list[dict[str, Any]],
        bank_txn_id: str,
        paid_at: str,
        recorded_at: str,
    ) -> None:
        for w in w_rows:
            wid = w["withdrawal_id"]
            ent_id = w["entity_id"]
            orig_ccy = w["currency"]
            orig_dec = self.org_service.get_currency_decimals(conn, orig_ccy)
            amt_q = quantize_amt(to_dec(w["amount"]) or Decimal("0"), orig_dec)

            conn.execute(
                """
                UPDATE withdrawals SET
                    status = 'RECONCILED',
                    bank_txn_id = ?,
                    reconciled_at = ?,
                    reconciled_recorded_at = ?
                WHERE withdrawal_id = ?
                """,
                (bank_txn_id, paid_at, recorded_at, wid),
            )
            self.account_service.reconcile_withdrawal_in_account(
                conn=conn,
                entity_id=ent_id,
                currency=orig_ccy,
                decimals=orig_dec,
                amount=amt_q,
                bank_txn_id=bank_txn_id,
                paid_at=paid_at,
                recorded_at=recorded_at,
            )

    def _retry_unmatched_bank_statements(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        payout_currency: str,
        recorded_at: str,
    ) -> None:
        unmatched = conn.execute(
            """
            SELECT * FROM bank_statements
            WHERE entity_id = ? AND currency = ? AND status = 'UNMATCHED'
            ORDER BY seq_id ASC
            """,
            (entity_id, payout_currency),
        ).fetchall()

        decimals = self.org_service.get_currency_decimals(conn, payout_currency)
        zero = quantize_amt(Decimal("0"), decimals)

        for st in unmatched:
            paid_q = quantize_amt(to_dec(st["paid_amount"]) or zero, decimals)
            fee_q = quantize_amt(to_dec(st["bank_fee"]) or zero, decimals)
            target_gross = quantize_amt(paid_q + fee_q, decimals)
            has_exp = bool(st["has_explicit_withdrawal_ids"])
            exp_ids = json.loads(st["requested_withdrawal_ids_json"] or "[]") if has_exp else None

            new_status, matched_ids = self._attempt_match_bank_statement(
                conn=conn,
                bank_txn_id=st["bank_txn_id"],
                entity_id=entity_id,
                currency=payout_currency,
                decimals=decimals,
                target_gross=target_gross,
                explicit_ids=exp_ids,
                paid_at=st["paid_at"],
                recorded_at=recorded_at,
            )
            if new_status != "UNMATCHED":
                conn.execute(
                    """
                    UPDATE bank_statements SET
                        status = ?,
                        matched_withdrawal_ids_json = ?,
                        matched_recorded_at = ?
                    WHERE bank_txn_id = ?
                    """,
                    (
                        new_status,
                        json.dumps(matched_ids, ensure_ascii=False),
                        recorded_at if new_status == "MATCHED" else None,
                        st["bank_txn_id"],
                    ),
                )

    # -------------------- #34 银行退汇冲正与退票费入账 --------------------
    def process_bank_return(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return_id = str(payload.get("return_id") or "").strip()
        withdrawal_id = str(payload.get("withdrawal_id") or "").strip()
        reason = str(payload.get("reason") or "BANK_RETURN").strip()
        returned_at = str(payload.get("returned_at") or "").strip()
        recorded_at = str(payload.get("recorded_at") or returned_at).strip()

        if not return_id or not withdrawal_id or not returned_at:
            return 400, {"ok": False, "error": "INVALID_BANK_RETURN_PAYLOAD"}
        try:
            parse_iso_dt(returned_at)
            parse_iso_dt(recorded_at)
            fee_dec = to_dec(payload.get("return_fee", "0.00"))
            if fee_dec is None or fee_dec < Decimal("0"):
                return 400, {"ok": False, "error": "INVALID_RETURN_FEE"}
        except Exception:
            return 400, {"ok": False, "error": "INVALID_RETURN_FIELDS"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT withdrawal_id, return_fee FROM bank_returns WHERE return_id = ?",
                (return_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "return_id": return_id,
                    "withdrawal_id": existing["withdrawal_id"],
                    "status": "RETURNED",
                    "return_fee": existing["return_fee"],
                }

            w_row = conn.execute(
                "SELECT * FROM withdrawals WHERE withdrawal_id = ?",
                (withdrawal_id,),
            ).fetchone()
            if not w_row:
                return 404, {"ok": False, "error": "WITHDRAWAL_NOT_FOUND"}
            if w_row["status"] == "RETURNED":
                return 409, {"ok": False, "error": "WITHDRAWAL_ALREADY_RETURNED"}

            entity_id = w_row["entity_id"]
            currency = w_row["currency"]
            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)
            zero_str = fmt_amt(zero, decimals)

            principal = quantize_amt(to_dec(w_row["amount"]) or zero, decimals)
            fee_q = quantize_amt(fee_dec, decimals)
            fee_str = fmt_amt(fee_q, decimals)
            prev_status = w_row["status"]

            # 1) 退回本金至已结算池并扣除退汇手续费（不足抵扣已有欠款与退汇费的差额计入 debt_balance）
            self.account_service.return_withdrawal_in_account(
                conn=conn,
                entity_id=entity_id,
                currency=currency,
                decimals=decimals,
                principal=principal,
                return_fee=fee_q,
                prev_status=prev_status,
                return_id=return_id,
                returned_at=returned_at,
                recorded_at=recorded_at,
            )

            conn.execute(
                """
                UPDATE withdrawals SET
                    status = 'RETURNED',
                    returned_at = ?,
                    returned_recorded_at = ?
                WHERE withdrawal_id = ?
                """,
                (returned_at, recorded_at, withdrawal_id),
            )
            conn.execute(
                """
                INSERT INTO bank_returns (
                    return_id, withdrawal_id, return_fee, reason, returned_at, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (return_id, withdrawal_id, fee_str, reason, returned_at, recorded_at),
            )

            # 2) 写入 BANK_RETURN_FEE 总账分录（对应主体记 -return_fee，customer_cash_delta 记 -return_fee，五方守恒）
            ent_type, country, m_id, a_id = self.org_service.get_entity_type_and_country(conn, entity_id)
            if country == "GLOBAL":
                rule_c = conn.execute(
                    "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY seq_id DESC LIMIT 1",
                    (currency,),
                ).fetchone()
                if rule_c:
                    country = rule_c["country"]

            natural_period = extract_period(returned_at)
            posting_period = self.org_service.resolve_open_period(conn, country, natural_period, recorded_at)

            m_delta = zero
            p_delta = zero
            a_delta = zero
            r_delta = zero
            r_id = None

            if ent_type == "AGENT":
                a_delta = quantize_amt(-fee_q, decimals)
                a_id = entity_id
            elif ent_type == "RIDER":
                r_delta = quantize_amt(-fee_q, decimals)
                r_id = entity_id
            elif ent_type == "HQ":
                p_delta = quantize_amt(-fee_q, decimals)
            else:
                m_delta = quantize_amt(-fee_q, decimals)
                m_id = entity_id

            c_delta = quantize_amt(-fee_q, decimals)

            seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
            next_seq = int(seq_row["next_seq"]) if seq_row else 1
            entry_id = f"LE_{next_seq:04d}"

            conn.execute(
                """
                INSERT INTO ledger_entries (
                    entry_id, order_id, entry_type, period, natural_period, country, currency,
                    store_id, merchant_id, agent_id, rider_id,
                    merchant_delta, platform_delta, agent_delta, rider_delta,
                    tax_delta, customer_cash_delta, net_items_delta,
                    platform_comm_delta, agent_comm_delta, ref_id,
                    tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
                ) VALUES (?, NULL, 'BANK_RETURN_FEE', ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'RELEASED', ?, ?, ?)
                """,
                (
                    entry_id,
                    posting_period,
                    natural_period,
                    country,
                    currency,
                    m_id,
                    a_id,
                    r_id,
                    fmt_amt(m_delta, decimals),
                    fmt_amt(p_delta, decimals),
                    fmt_amt(a_delta, decimals),
                    fmt_amt(r_delta, decimals),
                    zero_str,
                    fmt_amt(c_delta, decimals),
                    zero_str,
                    zero_str,
                    zero_str,
                    return_id,
                    returned_at,
                    recorded_at,
                    f"Bank return fee ({reason}: {return_id})",
                ),
            )
            maybe_trigger_named_fault("BANK_RETURN")

        return 200, {
            "ok": True,
            "return_id": return_id,
            "withdrawal_id": withdrawal_id,
            "status": "RETURNED",
            "return_fee": fee_str,
        }

    # -------------------- #35 会计期间守恒校验与封账 --------------------
    def close_period(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        country = str(payload.get("country") or "").strip().upper()
        period = str(payload.get("period") or "").strip()
        closed_at = str(payload.get("closed_at") or "").strip()

        if not country or not period or not closed_at:
            return 400, {"ok": False, "error": "INVALID_PERIOD_CLOSE_PAYLOAD"}
        try:
            parse_iso_dt(closed_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_CLOSED_AT"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT entry_count FROM closed_periods WHERE country = ? AND period = ?",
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

            entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE country = ? AND period = ? ORDER BY seq_id ASC",
                (country, period),
            ).fetchall()

            for le in entries:
                m_d = to_dec(le["merchant_delta"]) or Decimal("0")
                p_d = to_dec(le["platform_delta"]) or Decimal("0")
                a_d = to_dec(le["agent_delta"]) or Decimal("0")
                r_d = to_dec(le["rider_delta"]) or Decimal("0")
                t_d = to_dec(le["tax_delta"]) or Decimal("0")
                c_d = to_dec(le["customer_cash_delta"]) or Decimal("0")
                if (m_d + p_d + a_d + r_d + t_d) != c_d:
                    return 409, {
                        "ok": False,
                        "error": "PERIOD_LEDGER_IMBALANCE",
                        "entry_id": le["entry_id"],
                    }

            entry_count = len(entries)
            conn.execute(
                """
                INSERT INTO closed_periods (country, period, closed_at, entry_count)
                VALUES (?, ?, ?, ?)
                """,
                (country, period, closed_at, entry_count),
            )
            maybe_trigger_named_fault("PERIOD_CLOSE")

        return 200, {
            "ok": True,
            "country": country,
            "period": period,
            "closed": True,
            "entry_count": entry_count,
        }

    # -------------------- #36 查询国家各会计期间状态 --------------------
    def get_periods_status(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        country = (query.get("country") or "").strip().upper()
        as_of = (query.get("as_of") or "").strip() or None
        if not country:
            return 400, {"ok": False, "error": "MISSING_COUNTRY"}
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            closed_rows = conn.execute(
                "SELECT period, closed_at, entry_count FROM closed_periods WHERE country = ?",
                (country,),
            ).fetchall()
            closed_map: dict[str, dict[str, Any]] = {}
            for cr in closed_rows:
                if as_of and not iso_le(cr["closed_at"], as_of):
                    continue
                closed_map[cr["period"]] = dict(cr)

            le_rows = conn.execute(
                "SELECT period, occurred_at, recorded_at FROM ledger_entries WHERE country = ?",
                (country,),
            ).fetchall()
            counts_by_period: dict[str, int] = {}
            for le in le_rows:
                if as_of and (not iso_le(le["recorded_at"], as_of) or not iso_le(le["occurred_at"], as_of)):
                    continue
                p = le["period"]
                counts_by_period[p] = counts_by_period.get(p, 0) + 1

            all_periods = sorted(set(closed_map.keys()) | set(counts_by_period.keys()))
            periods_out = []
            for p in all_periods:
                c_info = closed_map.get(p)
                is_closed = c_info is not None
                periods_out.append({
                    "period": p,
                    "closed": is_closed,
                    "closed_at": c_info["closed_at"] if is_closed else None,
                    "entry_count": counts_by_period.get(p, c_info["entry_count"] if is_closed else 0),
                })

            return 200, {
                "ok": True,
                "country": country,
                "periods": periods_out,
            }
        finally:
            conn.close()

    # -------------------- #37 年度返点与累进佣金跨期追溯重算 --------------------
    def recalculate_rebates(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        recalc_id = str(payload.get("recalc_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        year_raw = payload.get("year")
        recalculated_at = str(payload.get("recalculated_at") or "").strip()

        if not recalc_id or not country or year_raw is None or not recalculated_at:
            return 400, {"ok": False, "error": "INVALID_REBATE_RECALC_PAYLOAD"}
        try:
            year = int(year_raw)
            parse_iso_dt(recalculated_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_YEAR_OR_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT response_json FROM rebate_recalculations WHERE recalc_id = ?",
                (recalc_id,),
            ).fetchone()
            if existing:
                return 200, json.loads(existing["response_json"])

            # 推导最早可用未关账期间：若当年最早月份已封账，从当年最早未封账月或 recalculated_at 所在未封账月落账
            closed_rows = conn.execute(
                "SELECT period FROM closed_periods WHERE country = ?",
                (country,),
            ).fetchall()
            closed_set = {r["period"] for r in closed_rows}
            start_natural = f"{year:04d}-01"
            resolved_period = self.org_service.resolve_open_period(
                conn,
                country=country,
                natural_period=start_natural,
                recorded_at=recalculated_at,
                force_min_recorded=(start_natural in closed_set),
            )

            # 查找该国该年度内所有已完单订单
            ord_rows = conn.execute(
                """
                SELECT * FROM orders
                WHERE country = ?
                  AND status = 'COMPLETED'
                  AND substr(occurred_at, 1, 4) = ?
                ORDER BY occurred_at ASC, order_id ASC
                """,
                (country, f"{year:04d}"),
            ).fetchall()

            # 按并购过户模式（CLEAN_CUTOFF vs ASSUME_LIABILITIES）将各门店订单归集到对应核算商家名下
            merch_buckets: dict[str, dict[str, Any]] = {}
            for o in ord_rows:
                if not iso_le(o["occurred_at"], recalculated_at):
                    continue
                eff_m, eff_a = self.org_service.resolve_liable_merchant_for_store_order(
                    conn=conn,
                    store_id=o["store_id"],
                    orig_merchant_id=o["merchant_id_at_occurrence"],
                    orig_agent_id=o["agent_id_at_occurrence"],
                    event_time=recalculated_at,
                    as_of=recalculated_at,
                )
                if not eff_m:
                    continue
                b = merch_buckets.setdefault(eff_m, {
                    "agent_id": eff_a,
                    "orders_by_month": {},
                    "order_ids": set(),
                    "source_merchants": {eff_m},
                })
                if o["merchant_id_at_occurrence"]:
                    b["source_merchants"].add(o["merchant_id_at_occurrence"])
                if eff_a and not b["agent_id"]:
                    b["agent_id"] = eff_a
                m_per = extract_period(o["occurred_at"])
                b["orders_by_month"].setdefault(m_per, []).append(dict(o))
                b["order_ids"].add(o["order_id"])

            adjustments: list[dict[str, Any]] = []
            for merchant_id in sorted(merch_buckets.keys()):
                b = merch_buckets[merchant_id]
                agent_id = b["agent_id"] or self.org_service.get_merchant_agent(conn, merchant_id, at_time=recalculated_at)

                # 获取截至 recalculated_at 最新已发布的国家规则（用于年度返点阶梯与币种）
                latest_country_rule = self.org_service.match_active_rule(
                    conn, country, f"{year:04d}-12-31T23:59:59Z", as_of=recalculated_at
                )
                if not latest_country_rule:
                    latest_country_rule = self.org_service.match_active_rule(
                        conn, country, recalculated_at, as_of=recalculated_at
                    )
                if not latest_country_rule:
                    continue

                ccy = latest_country_rule["settlement_currency"]
                decimals = int(latest_country_rule["currency_decimals"])
                zero = quantize_amt(Decimal("0"), decimals)
                zero_str = fmt_amt(zero, decimals)

                annual_valid_gmv = zero
                total_target_p_comm = zero
                total_target_a_comm = zero
                booked_p_comm = zero
                booked_a_comm = zero

                # 逐月重算超额累进佣金并汇总已入账订单佣金
                for m_per in sorted(b["orders_by_month"].keys()):
                    m_orders = b["orders_by_month"][m_per]
                    sample_ts = m_orders[-1]["occurred_at"]
                    store_ids_in_month = {mo["store_id"] for mo in m_orders}
                    single_store = next(iter(store_ids_in_month)) if len(store_ids_in_month) == 1 else None

                    eff_rule = self.org_service.get_effective_rule_for_order(
                        conn=conn,
                        country=country,
                        store_id=single_store,
                        merchant_id=merchant_id,
                        at_time=sample_ts,
                        fallback_at_time=recalculated_at,
                        as_of=recalculated_at,
                    ) or latest_country_rule

                    month_gmv = zero
                    for mo in m_orders:
                        oid = mo["order_id"]
                        o_les = conn.execute(
                            "SELECT * FROM ledger_entries WHERE order_id = ? AND entry_type IN ('SETTLEMENT', 'REFUND') ORDER BY seq_id ASC",
                            (oid,),
                        ).fetchall()
                        for le in o_les:
                            if not iso_le(le["occurred_at"], recalculated_at):
                                continue
                            ni_d = quantize_amt(to_dec(le["net_items_delta"]) or zero, decimals)
                            month_gmv = quantize_amt(month_gmv + ni_d, decimals)

                            if le["platform_comm_delta"] is not None:
                                booked_p_comm = quantize_amt(booked_p_comm + (to_dec(le["platform_comm_delta"]) or zero), decimals)
                                booked_a_comm = quantize_amt(booked_a_comm + (to_dec(le["agent_comm_delta"]) or zero), decimals)
                            elif le["entry_type"] == "SETTLEMENT":
                                a_c = quantize_amt(to_dec(le["agent_delta"]) or zero, decimals)
                                m_c = quantize_amt(to_dec(le["merchant_delta"]) or zero, decimals)
                                p_c = max(zero, quantize_amt(ni_d - m_c - a_c, decimals))
                                booked_p_comm = quantize_amt(booked_p_comm + p_c, decimals)
                                booked_a_comm = quantize_amt(booked_a_comm + a_c, decimals)

                    month_gmv = max(zero, month_gmv)
                    annual_valid_gmv = quantize_amt(annual_valid_gmv + month_gmv, decimals)

                    mp_comm, ma_comm = compute_progressive_commission(
                        start_gmv=zero,
                        delta_gmv=month_gmv,
                        commission_tiers=eff_rule.get("commission_tiers") or [],
                        decimals=decimals,
                    )
                    total_target_p_comm = quantize_amt(total_target_p_comm + mp_comm, decimals)
                    total_target_a_comm = quantize_amt(total_target_a_comm + ma_comm, decimals)

                # 统计该商家（及被 ASSUME_LIABILITIES 整体并入且不再独立存在的前序商家）已入账的与该年度相关的历史 ADJUSTMENT 分录
                assumed_only = [
                    sm for sm in b["source_merchants"]
                    if sm == merchant_id or sm not in merch_buckets
                ]
                placeholders = ",".join("?" for _ in assumed_only)
                adj_les = conn.execute(
                    f"""
                    SELECT platform_delta, agent_delta, platform_comm_delta, agent_comm_delta, period, natural_period, explanation
                    FROM ledger_entries
                    WHERE merchant_id IN ({placeholders}) AND country = ? AND entry_type = 'ADJUSTMENT'
                    ORDER BY seq_id ASC
                    """,
                    (*assumed_only, country),
                ).fetchall()
                for ale in adj_les:
                    nat_p = ale["natural_period"] or ale["period"] or ""
                    exp_s = ale["explanation"] or ""
                    if (
                        nat_p.startswith(f"{year:04d}-")
                        or f"[source_year={year}]" in exp_s
                        or f"[source_period={year}-" in exp_s
                    ):
                        p_adj = to_dec(ale["platform_comm_delta"] if ale["platform_comm_delta"] is not None else ale["platform_delta"]) or zero
                        a_adj = to_dec(ale["agent_comm_delta"] if ale["agent_comm_delta"] is not None else ale["agent_delta"]) or zero
                        booked_p_comm = quantize_amt(booked_p_comm + p_adj, decimals)
                        booked_a_comm = quantize_amt(booked_a_comm + a_adj, decimals)

                # 计算全年达标返点（取满足 min_annual_gmv <= annual_valid_gmv 的最高档 rebate_rate，由平台返还商家）
                rebate_tiers = latest_country_rule.get("annual_rebate_tiers") or []
                matched_rebate_rate = Decimal("0")
                best_min_gmv = Decimal("-1")
                for rt in rebate_tiers:
                    min_ag = to_dec(rt.get("min_annual_gmv", "0")) or Decimal("0")
                    r_rate = to_dec(rt.get("rebate_rate", "0")) or Decimal("0")
                    if annual_valid_gmv >= min_ag and min_ag >= best_min_gmv:
                        best_min_gmv = min_ag
                        matched_rebate_rate = r_rate

                annual_rebate_amt = quantize_amt(annual_valid_gmv * matched_rebate_rate, decimals)

                # 平台最终应得净额 = 全年各月应缴平台佣金 - 年度达标返点
                desired_net_p = quantize_amt(total_target_p_comm - annual_rebate_amt, decimals)
                desired_net_a = total_target_a_comm

                delta_p = quantize_amt(desired_net_p - booked_p_comm, decimals)
                delta_a = quantize_amt(desired_net_a - booked_a_comm, decimals)
                delta_m = quantize_amt(-(delta_p + delta_a), decimals)

                if delta_p == zero and delta_a == zero:
                    continue

                seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) + 1 AS next_seq FROM ledger_entries").fetchone()
                next_seq = int(seq_row["next_seq"]) if seq_row else 1
                entry_id = f"LE_{next_seq:04d}"

                conn.execute(
                    """
                    INSERT INTO ledger_entries (
                        entry_id, order_id, entry_type, period, natural_period, country, currency,
                        store_id, merchant_id, agent_id, rider_id,
                        merchant_delta, platform_delta, agent_delta, rider_delta,
                        tax_delta, customer_cash_delta, net_items_delta,
                        platform_comm_delta, agent_comm_delta, ref_id,
                        tax_breakdown_json, funds_effect, occurred_at, recorded_at, explanation
                    ) VALUES (?, NULL, 'ADJUSTMENT', ?, ?, ?, ?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'RELEASED', ?, ?, ?)
                    """,
                    (
                        entry_id,
                        resolved_period,
                        f"{year:04d}-12",
                        country,
                        ccy,
                        merchant_id,
                        agent_id,
                        fmt_amt(delta_m, decimals),
                        fmt_amt(delta_p, decimals),
                        fmt_amt(delta_a, decimals),
                        zero_str,
                        zero_str,
                        zero_str,
                        zero_str,
                        fmt_amt(delta_p, decimals),
                        fmt_amt(delta_a, decimals),
                        recalc_id,
                        recalculated_at,
                        recalculated_at,
                        f"Annual rebate and progressive commission recalculation [source_year={year}] ({recalc_id})",
                    ),
                )

                self.account_service.apply_settled_delta(
                    conn, merchant_id, ccy, decimals, delta_m, recalc_id, "ANNUAL_REBATE_RECALC", recalculated_at, recalculated_at
                )
                if agent_id and delta_a != zero:
                    self.account_service.apply_settled_delta(
                        conn, agent_id, ccy, decimals, delta_a, recalc_id, "ANNUAL_REBATE_RECALC", recalculated_at, recalculated_at
                    )
                self.account_service.apply_settled_delta(
                    conn, "HQ", ccy, decimals, delta_p, recalc_id, "ANNUAL_REBATE_RECALC", recalculated_at, recalculated_at
                )

                adjustments.append({
                    "merchant_id": merchant_id,
                    "currency": ccy,
                    "delta_merchant_net": fmt_amt(delta_m, decimals),
                    "delta_platform_net": fmt_amt(delta_p, decimals),
                    "delta_agent_net": fmt_amt(delta_a, decimals),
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
                (recalc_id, country, year, recalculated_at, resolved_period, json.dumps(resp, ensure_ascii=False)),
            )
            maybe_trigger_named_fault("REBATE_RECALCULATE")
            return 200, resp

    # -------------------- #38 总部全量双时间线审计快照导出 --------------------
    def get_audit_snapshot(self, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            actor_id = (get_actor_id() or "HQ").strip() or "HQ"
            org_map = self.org_service.resolve_org_map(conn, as_of=as_of)
            is_hq = (actor_id == "HQ") or (actor_id in org_map and org_map[actor_id].get("node_type") == "HQ")
            if not is_hq:
                return 403, {"ok": False, "error": "FORBIDDEN"}

            # 1) orders
            ord_rows = conn.execute("SELECT * FROM orders ORDER BY ordered_at ASC, order_id ASC").fetchall()
            orders_out = []
            for o in ord_rows:
                if as_of and not iso_le(o["created_recorded_at"], as_of):
                    continue
                if as_of and o["settled_recorded_at"] and not iso_le(o["settled_recorded_at"], as_of):
                    eff_st = "CREATED"
                    eff_fs = "UNSETTLED"
                else:
                    eff_st = o["status"]
                    if o["funds_stage"] == "RELEASED" and as_of and o["release_recorded_at"]:
                        if not iso_le(o["release_recorded_at"], as_of) or not iso_le(o["released_at"], as_of):
                            eff_fs = "PENDING"
                        else:
                            eff_fs = "RELEASED"
                    else:
                        eff_fs = o["funds_stage"]

                orders_out.append({
                    "order_id": o["order_id"],
                    "country": o["country"],
                    "store_id": o["store_id"],
                    "status": eff_st,
                    "funds_stage": eff_fs,
                    "settlement_currency": o["settlement_currency"] or o["order_currency"],
                })

            # 2) ledger_entries
            le_rows = conn.execute("SELECT * FROM ledger_entries ORDER BY seq_id ASC").fetchall()
            ledger_out = []
            for le in le_rows:
                if as_of and (not iso_le(le["recorded_at"], as_of) or not iso_le(le["occurred_at"], as_of)):
                    continue
                ledger_out.append({
                    "entry_id": le["entry_id"],
                    "order_id": le["order_id"],
                    "entry_type": le["entry_type"],
                    "country": le["country"],
                    "period": le["period"],
                    "currency": le["currency"],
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
                })

            # 3) accounts
            acc_pairs = conn.execute(
                "SELECT entity_id, currency FROM accounts ORDER BY entity_id ASC, currency ASC"
            ).fetchall()
            accounts_out = []
            for ap in acc_pairs:
                _, b_resp = self.account_service.get_account_balance(
                    ap["entity_id"],
                    {"currency": ap["currency"], **({"as_of": as_of} if as_of else {})},
                )
                accounts_out.append({
                    "entity_id": ap["entity_id"],
                    "currency": ap["currency"],
                    "pending_balance": b_resp["pending_balance"],
                    "settled_balance": b_resp["settled_balance"],
                    "frozen_balance": b_resp["frozen_balance"],
                    "debt_balance": b_resp["debt_balance"],
                    "withdrawn_total": b_resp["withdrawn_total"],
                    "pending_withdrawal": b_resp["pending_withdrawal"],
                    "available_balance": b_resp["available_balance"],
                })

            # 4) campaigns
            camp_rows = conn.execute("SELECT campaign_id, recorded_at FROM campaigns ORDER BY campaign_id ASC").fetchall()
            campaigns_out = []
            for cr in camp_rows:
                if as_of and not iso_le(cr["recorded_at"], as_of):
                    continue
                st_c, c_resp = self.org_service.get_campaign(
                    cr["campaign_id"], {"as_of": as_of} if as_of else {}
                )
                if st_c == 200:
                    campaigns_out.append({
                        "campaign_id": c_resp["campaign_id"],
                        "currency": c_resp["currency"],
                        "budget_cap": c_resp["budget_cap"],
                        "budget_used": c_resp["budget_used"],
                        "budget_remaining": c_resp["budget_remaining"],
                    })

            # 5) closed_periods
            cp_rows = conn.execute("SELECT country, period, closed_at FROM closed_periods ORDER BY country ASC, period ASC").fetchall()
            closed_periods_out = []
            for cp in cp_rows:
                if as_of and not iso_le(cp["closed_at"], as_of):
                    continue
                closed_periods_out.append({
                    "country": cp["country"],
                    "period": cp["period"],
                    "closed_at": cp["closed_at"],
                })

            # 6) withdrawals
            wd_rows = conn.execute("SELECT * FROM withdrawals ORDER BY seq_id ASC").fetchall()
            withdrawals_out = []
            for w in wd_rows:
                if as_of and (not iso_le(w["recorded_at"], as_of) or not iso_le(w["requested_at"], as_of)):
                    continue
                eff_w_status = w["status"]
                if as_of:
                    if w["status"] == "RETURNED" and w["returned_recorded_at"]:
                        if not iso_le(w["returned_recorded_at"], as_of) or not iso_le(w["returned_at"], as_of):
                            if w["reconciled_recorded_at"] and iso_le(w["reconciled_recorded_at"], as_of):
                                eff_w_status = "RECONCILED"
                            else:
                                eff_w_status = "PENDING"
                    elif w["status"] == "RECONCILED" and w["reconciled_recorded_at"]:
                        if not iso_le(w["reconciled_recorded_at"], as_of) or not iso_le(w["reconciled_at"], as_of):
                            eff_w_status = "PENDING"

                withdrawals_out.append({
                    "withdrawal_id": w["withdrawal_id"],
                    "entity_id": w["entity_id"],
                    "amount": w["amount"],
                    "currency": w["currency"],
                    "payout_currency": w["payout_currency"],
                    "payout_amount": w["payout_amount"],
                    "status": eff_w_status,
                })

            # 7) bank_statements
            bs_rows = conn.execute("SELECT * FROM bank_statements ORDER BY seq_id ASC").fetchall()
            bank_statements_out = []
            for bs in bs_rows:
                if as_of and (not iso_le(bs["recorded_at"], as_of) or not iso_le(bs["paid_at"], as_of)):
                    continue
                eff_bs_status = bs["status"]
                if as_of and eff_bs_status == "MATCHED" and bs["matched_recorded_at"]:
                    if not iso_le(bs["matched_recorded_at"], as_of):
                        eff_bs_status = "UNMATCHED"
                bank_statements_out.append({
                    "bank_txn_id": bs["bank_txn_id"],
                    "entity_id": bs["entity_id"],
                    "currency": bs["currency"],
                    "paid_amount": bs["paid_amount"],
                    "bank_fee": bs["bank_fee"],
                    "status": eff_bs_status,
                })

            # 8) pending_out_of_order
            pending_ooo: list[dict[str, Any]] = []
            poe_rows = conn.execute("SELECT order_id, event_type, event_id, recorded_at FROM pending_order_events").fetchall()
            for r in poe_rows:
                if as_of and not iso_le(r["recorded_at"], as_of):
                    continue
                pending_ooo.append({"type": f"ORDER_{r['event_type']}", "ref_id": r["order_id"], "event_id": r["event_id"]})

            pre_rows = conn.execute("SELECT refund_id, order_id, recorded_at FROM pending_refund_events").fetchall()
            for r in pre_rows:
                if as_of and not iso_le(r["recorded_at"], as_of):
                    continue
                pending_ooo.append({"type": "REFUND", "ref_id": r["refund_id"], "order_id": r["order_id"]})

            for bs in bank_statements_out:
                if bs["status"] == "UNMATCHED":
                    pending_ooo.append({"type": "BANK_STATEMENT", "ref_id": bs["bank_txn_id"]})

            return 200, {
                "ok": True,
                "as_of": as_of,
                "orders": orders_out,
                "ledger_entries": ledger_out,
                "accounts": accounts_out,
                "campaigns": campaigns_out,
                "closed_periods": closed_periods_out,
                "withdrawals": withdrawals_out,
                "bank_statements": bank_statements_out,
                "pending_out_of_order": pending_ooo,
            }
        finally:
            conn.close()
