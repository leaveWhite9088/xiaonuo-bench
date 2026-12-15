# -*- coding: utf-8 -*-
"""实体多资金池账户管理、T+N 担保期满释放、穿仓欠款追偿、并购在途划转与提现资金池服务（#10–#11, #24, #31–#34）。"""
from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

from db import DatabaseManager, get_actor_id
from org_service import OrgRuleService
from utils import (
    add_days_iso,
    fmt_amt,
    iso_le,
    maybe_trigger_named_fault,
    parse_iso_dt,
    quantize_amt,
    to_dec,
)


class AccountService:
    def __init__(self, db: DatabaseManager, org_service: OrgRuleService) -> None:
        self.db = db
        self.org_service = org_service

    def ensure_account_row(self, conn: sqlite3.Connection, entity_id: str, currency: str, decimals: int) -> dict[str, Decimal]:
        row = conn.execute(
            "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
            (entity_id, currency),
        ).fetchone()
        zero = quantize_amt(Decimal("0"), decimals)
        if not row:
            z_str = fmt_amt(zero, decimals)
            conn.execute(
                """
                INSERT INTO accounts (
                    entity_id, currency, pending_balance, settled_balance,
                    frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (entity_id, currency, z_str, z_str, z_str, z_str, z_str, z_str),
            )
            return {
                "pending_balance": zero,
                "settled_balance": zero,
                "frozen_balance": zero,
                "debt_balance": zero,
                "withdrawn_total": zero,
                "pending_withdrawal": zero,
            }
        return {
            "pending_balance": quantize_amt(to_dec(row["pending_balance"]) or zero, decimals),
            "settled_balance": quantize_amt(to_dec(row["settled_balance"]) or zero, decimals),
            "frozen_balance": quantize_amt(to_dec(row["frozen_balance"]) or zero, decimals),
            "debt_balance": quantize_amt(to_dec(row["debt_balance"]) or zero, decimals),
            "withdrawn_total": quantize_amt(to_dec(row["withdrawn_total"]) or zero, decimals),
            "pending_withdrawal": quantize_amt(to_dec(row["pending_withdrawal"]) or zero, decimals),
        }

    def save_account_and_movement(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        decimals: int,
        state: dict[str, Decimal],
        deltas: dict[str, Decimal],
        movement_type: str,
        ref_id: str,
        occurred_at: str,
        recorded_at: str,
    ) -> None:
        zero = quantize_amt(Decimal("0"), decimals)
        conn.execute(
            """
            UPDATE accounts SET
                pending_balance = ?,
                settled_balance = ?,
                frozen_balance = ?,
                debt_balance = ?,
                withdrawn_total = ?,
                pending_withdrawal = ?
            WHERE entity_id = ? AND currency = ?
            """,
            (
                fmt_amt(state["pending_balance"], decimals),
                fmt_amt(state["settled_balance"], decimals),
                fmt_amt(state["frozen_balance"], decimals),
                fmt_amt(state["debt_balance"], decimals),
                fmt_amt(state["withdrawn_total"], decimals),
                fmt_amt(state["pending_withdrawal"], decimals),
                entity_id,
                currency,
            ),
        )
        conn.execute(
            """
            INSERT INTO account_movements (
                entity_id, currency, movement_type, ref_id,
                pending_delta, settled_delta, frozen_delta,
                debt_delta, withdrawn_delta, pending_withdrawal_delta,
                occurred_at, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_id,
                currency,
                movement_type,
                ref_id,
                fmt_amt(deltas.get("pending_delta", zero), decimals),
                fmt_amt(deltas.get("settled_delta", zero), decimals),
                fmt_amt(deltas.get("frozen_delta", zero), decimals),
                fmt_amt(deltas.get("debt_delta", zero), decimals),
                fmt_amt(deltas.get("withdrawn_delta", zero), decimals),
                fmt_amt(deltas.get("pending_withdrawal_delta", zero), decimals),
                occurred_at,
                recorded_at,
            ),
        )

    def apply_settled_delta(
        self,
        conn: sqlite3.Connection,
        entity_id: str | None,
        currency: str,
        decimals: int,
        raw_delta: Decimal,
        ref_id: str,
        movement_type: str,
        occurred_at: str,
        recorded_at: str,
    ) -> Decimal:
        """直接对实体已释放结算池 settled_balance 增减；若扣穿则转入 debt_balance 并返回新增欠款额。"""
        zero = quantize_amt(Decimal("0"), decimals)
        if not entity_id:
            return zero
        delta = quantize_amt(raw_delta, decimals)
        if delta == zero:
            return zero

        state = self.ensure_account_row(conn, entity_id, currency, decimals)
        s_delta = zero
        d_delta = zero
        debt_incurred = zero

        if delta > zero:
            repay = min(state["debt_balance"], delta)
            state["debt_balance"] = quantize_amt(state["debt_balance"] - repay, decimals)
            add_s = quantize_amt(delta - repay, decimals)
            state["settled_balance"] = quantize_amt(state["settled_balance"] + add_s, decimals)
            s_delta = add_s
            d_delta = quantize_amt(-repay, decimals)
        else:
            need = quantize_amt(-delta, decimals)
            from_settled = min(state["settled_balance"], need)
            if from_settled > zero:
                state["settled_balance"] = quantize_amt(state["settled_balance"] - from_settled, decimals)
                s_delta = quantize_amt(-from_settled, decimals)
                need = quantize_amt(need - from_settled, decimals)
            if need > zero:
                state["debt_balance"] = quantize_amt(state["debt_balance"] + need, decimals)
                d_delta = need
                debt_incurred = need

        self.save_account_and_movement(
            conn,
            entity_id,
            currency,
            decimals,
            state,
            {"settled_delta": s_delta, "debt_delta": d_delta},
            movement_type=movement_type,
            ref_id=ref_id,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )
        return debt_incurred

    def adjust_frozen_balance(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        decimals: int,
        freeze_delta: Decimal,
        ref_id: str,
        movement_type: str,
        occurred_at: str,
        recorded_at: str,
    ) -> None:
        zero = quantize_amt(Decimal("0"), decimals)
        delta = quantize_amt(freeze_delta, decimals)
        if delta == zero:
            return
        state = self.ensure_account_row(conn, entity_id, currency, decimals)
        new_frozen = max(zero, quantize_amt(state["frozen_balance"] + delta, decimals))
        actual_delta = quantize_amt(new_frozen - state["frozen_balance"], decimals)
        state["frozen_balance"] = new_frozen
        self.save_account_and_movement(
            conn,
            entity_id,
            currency,
            decimals,
            state,
            {"frozen_delta": actual_delta},
            movement_type=movement_type,
            ref_id=ref_id,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
        )

    def transfer_pending_lots_for_store(
        self,
        conn: sqlite3.Connection,
        store_id: str,
        new_merchant_id: str,
        transfer_id: str,
        effective_from: str,
        recorded_at: str,
    ) -> None:
        """在 ASSUME_LIABILITIES 承债并购模式下，将该门店尚未释放的在途商家担保款划转至新商家名下。"""
        pending_orders = conn.execute(
            """
            SELECT order_id, merchant_id_at_occurrence, settlement_currency, currency_decimals
            FROM orders
            WHERE store_id = ? AND funds_stage = 'PENDING' AND status IN ('COMPLETED', 'CANCELLED')
            """,
            (store_id,),
        ).fetchall()

        for ord_row in pending_orders:
            oid = ord_row["order_id"]
            old_m = ord_row["merchant_id_at_occurrence"]
            if not old_m or old_m == new_merchant_id:
                continue
            decimals = int(ord_row["currency_decimals"] if ord_row["currency_decimals"] is not None else 2)
            zero = quantize_amt(Decimal("0"), decimals)

            lots = conn.execute(
                "SELECT lot_id, entity_id, currency, remaining_pending FROM account_lots "
                "WHERE order_id = ? AND entity_id = ? AND status = 'PENDING'",
                (oid, old_m),
            ).fetchall()

            for lot in lots:
                ccy = lot["currency"]
                rem = quantize_amt(to_dec(lot["remaining_pending"]) or zero, decimals)
                conn.execute(
                    "UPDATE account_lots SET entity_id = ? WHERE lot_id = ?",
                    (new_merchant_id, lot["lot_id"]),
                )
                if rem > zero:
                    old_state = self.ensure_account_row(conn, old_m, ccy, decimals)
                    actual_move = min(old_state["pending_balance"], rem)
                    old_state["pending_balance"] = quantize_amt(old_state["pending_balance"] - actual_move, decimals)
                    self.save_account_and_movement(
                        conn,
                        old_m,
                        ccy,
                        decimals,
                        old_state,
                        {"pending_delta": quantize_amt(-actual_move, decimals)},
                        movement_type="STORE_TRANSFER_OUT",
                        ref_id=transfer_id,
                        occurred_at=effective_from,
                        recorded_at=recorded_at,
                    )

                    new_state = self.ensure_account_row(conn, new_merchant_id, ccy, decimals)
                    new_state["pending_balance"] = quantize_amt(new_state["pending_balance"] + actual_move, decimals)
                    self.save_account_and_movement(
                        conn,
                        new_merchant_id,
                        ccy,
                        decimals,
                        new_state,
                        {"pending_delta": actual_move},
                        movement_type="STORE_TRANSFER_IN",
                        ref_id=transfer_id,
                        occurred_at=effective_from,
                        recorded_at=recorded_at,
                    )

    def request_withdrawal_in_account(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        decimals: int,
        amount: Decimal,
        withdrawal_id: str,
        requested_at: str,
        recorded_at: str,
    ) -> tuple[bool, str]:
        """校验无欠款且可用余额充足后，将原币本金从 settled_balance 冻结入 pending_withdrawal。"""
        zero = quantize_amt(Decimal("0"), decimals)
        amt_q = quantize_amt(amount, decimals)
        state = self.ensure_account_row(conn, entity_id, currency, decimals)

        if state["debt_balance"] > zero:
            return False, "ENTITY_HAS_UNPAID_DEBT"

        avail = max(zero, quantize_amt(state["settled_balance"] - state["frozen_balance"] - state["debt_balance"], decimals))
        if amt_q > avail:
            return False, "INSUFFICIENT_AVAILABLE_BALANCE"

        state["settled_balance"] = quantize_amt(state["settled_balance"] - amt_q, decimals)
        state["pending_withdrawal"] = quantize_amt(state["pending_withdrawal"] + amt_q, decimals)
        self.save_account_and_movement(
            conn,
            entity_id,
            currency,
            decimals,
            state,
            {
                "settled_delta": quantize_amt(-amt_q, decimals),
                "pending_withdrawal_delta": amt_q,
            },
            movement_type="WITHDRAWAL_REQUEST",
            ref_id=withdrawal_id,
            occurred_at=requested_at,
            recorded_at=recorded_at,
        )
        return True, ""

    def reconcile_withdrawal_in_account(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        decimals: int,
        amount: Decimal,
        bank_txn_id: str,
        paid_at: str,
        recorded_at: str,
    ) -> None:
        """银行水单核销匹配：原币本金从 pending_withdrawal 转入 withdrawn_total。"""
        zero = quantize_amt(Decimal("0"), decimals)
        amt_q = quantize_amt(amount, decimals)
        state = self.ensure_account_row(conn, entity_id, currency, decimals)

        actual_move = min(state["pending_withdrawal"], amt_q)
        state["pending_withdrawal"] = quantize_amt(state["pending_withdrawal"] - actual_move, decimals)
        state["withdrawn_total"] = quantize_amt(state["withdrawn_total"] + amt_q, decimals)
        self.save_account_and_movement(
            conn,
            entity_id,
            currency,
            decimals,
            state,
            {
                "pending_withdrawal_delta": quantize_amt(-actual_move, decimals),
                "withdrawn_delta": amt_q,
            },
            movement_type="WITHDRAWAL_RECONCILED",
            ref_id=bank_txn_id,
            occurred_at=paid_at,
            recorded_at=recorded_at,
        )

    def return_withdrawal_in_account(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        decimals: int,
        principal: Decimal,
        return_fee: Decimal,
        prev_status: str,
        return_id: str,
        returned_at: str,
        recorded_at: str,
    ) -> None:
        """银行退汇冲正：将原提现本金从 pending_withdrawal 或 withdrawn_total 退回已结算池，优先抵扣已有欠款与退汇手续费。"""
        zero = quantize_amt(Decimal("0"), decimals)
        prin_q = quantize_amt(principal, decimals)
        fee_q = quantize_amt(return_fee, decimals)
        state = self.ensure_account_row(conn, entity_id, currency, decimals)

        pw_delta = zero
        w_delta = zero
        if (prev_status or "").upper() == "PENDING":
            take = min(state["pending_withdrawal"], prin_q)
            state["pending_withdrawal"] = quantize_amt(state["pending_withdrawal"] - take, decimals)
            pw_delta = quantize_amt(-take, decimals)
        else:
            take = min(state["withdrawn_total"], prin_q)
            state["withdrawn_total"] = quantize_amt(state["withdrawn_total"] - take, decimals)
            w_delta = quantize_amt(-take, decimals)

        old_settled = state["settled_balance"]
        old_debt = state["debt_balance"]

        pool_funds = quantize_amt(old_settled + prin_q, decimals)
        obligations = quantize_amt(old_debt + fee_q, decimals)
        if pool_funds >= obligations:
            new_settled = quantize_amt(pool_funds - obligations, decimals)
            new_debt = zero
        else:
            new_settled = zero
            new_debt = quantize_amt(obligations - pool_funds, decimals)

        state["settled_balance"] = new_settled
        state["debt_balance"] = new_debt

        self.save_account_and_movement(
            conn,
            entity_id,
            currency,
            decimals,
            state,
            {
                "settled_delta": quantize_amt(new_settled - old_settled, decimals),
                "debt_delta": quantize_amt(new_debt - old_debt, decimals),
                "withdrawn_delta": w_delta,
                "pending_withdrawal_delta": pw_delta,
            },
            movement_type="BANK_RETURN",
            ref_id=return_id,
            occurred_at=returned_at,
            recorded_at=recorded_at,
        )

    def apply_order_settlement_to_accounts(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        currency: str,
        decimals: int,
        entity_deltas: list[tuple[str | None, Decimal]],
        occurred_at: str,
        recorded_at: str,
        direct_settled: bool = False,
    ) -> None:
        zero = quantize_amt(Decimal("0"), decimals)
        for entity_id, raw_delta in entity_deltas:
            if not entity_id:
                continue
            delta = quantize_amt(raw_delta, decimals)
            if delta == zero:
                continue

            if direct_settled:
                self.apply_settled_delta(
                    conn, entity_id, currency, decimals, delta, order_id, "ORDER_SETTLEMENT", occurred_at, recorded_at
                )
                continue

            state = self.ensure_account_row(conn, entity_id, currency, decimals)
            if delta > zero:
                state["pending_balance"] = quantize_amt(state["pending_balance"] + delta, decimals)
                conn.execute(
                    """
                    INSERT INTO account_lots (
                        order_id, entity_id, currency, initial_pending, remaining_pending,
                        status, occurred_at, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (
                        order_id,
                        entity_id,
                        currency,
                        fmt_amt(delta, decimals),
                        fmt_amt(delta, decimals),
                        occurred_at,
                        recorded_at,
                    ),
                )
                self.save_account_and_movement(
                    conn,
                    entity_id,
                    currency,
                    decimals,
                    state,
                    {"pending_delta": delta},
                    movement_type="ORDER_SETTLEMENT",
                    ref_id=order_id,
                    occurred_at=occurred_at,
                    recorded_at=recorded_at,
                )
            else:
                self.apply_order_adjustment_to_accounts(
                    conn=conn,
                    order_id=order_id,
                    funds_stage="PENDING",
                    currency=currency,
                    decimals=decimals,
                    entity_deltas=[(entity_id, delta)],
                    ref_id=order_id,
                    movement_type="ORDER_SETTLEMENT",
                    occurred_at=occurred_at,
                    recorded_at=recorded_at,
                )

    def apply_order_adjustment_to_accounts(
        self,
        conn: sqlite3.Connection,
        order_id: str,
        funds_stage: str,
        currency: str,
        decimals: int,
        entity_deltas: list[tuple[str | None, Decimal]],
        ref_id: str,
        movement_type: str,
        occurred_at: str,
        recorded_at: str,
    ) -> None:
        zero = quantize_amt(Decimal("0"), decimals)
        is_pending = (funds_stage or "").upper() == "PENDING"

        for entity_id, raw_delta in entity_deltas:
            if not entity_id:
                continue
            delta = quantize_amt(raw_delta, decimals)
            if delta == zero:
                continue

            if not is_pending:
                self.apply_settled_delta(
                    conn, entity_id, currency, decimals, delta, ref_id, movement_type, occurred_at, recorded_at
                )
                continue

            state = self.ensure_account_row(conn, entity_id, currency, decimals)
            if delta > zero:
                state["pending_balance"] = quantize_amt(state["pending_balance"] + delta, decimals)
                conn.execute(
                    """
                    INSERT INTO account_lots (
                        order_id, entity_id, currency, initial_pending, remaining_pending,
                        status, occurred_at, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (
                        order_id,
                        entity_id,
                        currency,
                        fmt_amt(delta, decimals),
                        fmt_amt(delta, decimals),
                        occurred_at,
                        recorded_at,
                    ),
                )
                self.save_account_and_movement(
                    conn,
                    entity_id,
                    currency,
                    decimals,
                    state,
                    {"pending_delta": delta},
                    movement_type=movement_type,
                    ref_id=ref_id,
                    occurred_at=occurred_at,
                    recorded_at=recorded_at,
                )
            else:
                need = quantize_amt(-delta, decimals)
                order_lots = conn.execute(
                    "SELECT lot_id, remaining_pending FROM account_lots "
                    "WHERE order_id = ? AND entity_id = ? AND currency = ? AND status = 'PENDING' ORDER BY lot_id ASC",
                    (order_id, entity_id, currency),
                ).fetchall()

                from_ord_pending = zero
                for lot in order_lots:
                    if need <= zero:
                        break
                    cur_rem = quantize_amt(to_dec(lot["remaining_pending"]) or zero, decimals)
                    if cur_rem <= zero:
                        continue
                    take = min(cur_rem, need, state["pending_balance"] - from_ord_pending)
                    if take <= zero:
                        continue
                    new_rem = quantize_amt(cur_rem - take, decimals)
                    conn.execute(
                        "UPDATE account_lots SET remaining_pending = ? WHERE lot_id = ?",
                        (fmt_amt(new_rem, decimals), lot["lot_id"]),
                    )
                    from_ord_pending = quantize_amt(from_ord_pending + take, decimals)
                    need = quantize_amt(need - take, decimals)

                p_delta = zero
                s_delta = zero
                d_delta = zero
                if from_ord_pending > zero:
                    state["pending_balance"] = quantize_amt(state["pending_balance"] - from_ord_pending, decimals)
                    p_delta = quantize_amt(-from_ord_pending, decimals)

                if need > zero:
                    from_settled = min(state["settled_balance"], need)
                    if from_settled > zero:
                        state["settled_balance"] = quantize_amt(state["settled_balance"] - from_settled, decimals)
                        s_delta = quantize_amt(-from_settled, decimals)
                        need = quantize_amt(need - from_settled, decimals)
                    if need > zero:
                        state["debt_balance"] = quantize_amt(state["debt_balance"] + need, decimals)
                        d_delta = need

                self.save_account_and_movement(
                    conn,
                    entity_id,
                    currency,
                    decimals,
                    state,
                    {"pending_delta": p_delta, "settled_delta": s_delta, "debt_delta": d_delta},
                    movement_type=movement_type,
                    ref_id=ref_id,
                    occurred_at=occurred_at,
                    recorded_at=recorded_at,
                )

    def _release_single_order_lots(
        self,
        conn: sqlite3.Connection,
        ord_row: sqlite3.Row | dict[str, Any],
        release_id: str,
        release_until: str,
        recorded_at: str,
    ) -> dict[str, Decimal]:
        oid = ord_row["order_id"]
        decimals = int(ord_row["currency_decimals"] if ord_row["currency_decimals"] is not None else 2)
        zero = quantize_amt(Decimal("0"), decimals)
        repaid_by_entity: dict[str, Decimal] = {}

        lots = conn.execute(
            "SELECT lot_id, entity_id, currency, remaining_pending FROM account_lots "
            "WHERE order_id = ? AND status = 'PENDING' ORDER BY lot_id ASC",
            (oid,),
        ).fetchall()

        for lot in lots:
            ent_id = lot["entity_id"]
            ccy = lot["currency"]
            rem = quantize_amt(to_dec(lot["remaining_pending"]) or zero, decimals)
            conn.execute(
                """
                UPDATE account_lots SET
                    remaining_pending = ?,
                    status = 'RELEASED',
                    released_at = ?,
                    release_recorded_at = ?,
                    release_id = ?
                WHERE lot_id = ?
                """,
                (fmt_amt(zero, decimals), release_until, recorded_at, release_id, lot["lot_id"]),
            )
            if rem > zero:
                state = self.ensure_account_row(conn, ent_id, ccy, decimals)
                actual_rel = min(state["pending_balance"], rem)
                state["pending_balance"] = quantize_amt(state["pending_balance"] - actual_rel, decimals)

                repay = min(state["debt_balance"], actual_rel)
                state["debt_balance"] = quantize_amt(state["debt_balance"] - repay, decimals)
                add_settled = quantize_amt(actual_rel - repay, decimals)
                state["settled_balance"] = quantize_amt(state["settled_balance"] + add_settled, decimals)

                repaid_by_entity[ent_id] = quantize_amt(repaid_by_entity.get(ent_id, zero) + repay, decimals)

                self.save_account_and_movement(
                    conn,
                    ent_id,
                    ccy,
                    decimals,
                    state,
                    {
                        "pending_delta": quantize_amt(-actual_rel, decimals),
                        "settled_delta": add_settled,
                        "debt_delta": quantize_amt(-repay, decimals),
                    },
                    movement_type="SETTLEMENT_RELEASE",
                    ref_id=release_id,
                    occurred_at=release_until,
                    recorded_at=recorded_at,
                )

        conn.execute(
            """
            UPDATE orders SET
                funds_stage = 'RELEASED',
                release_id = ?,
                released_at = ?,
                release_recorded_at = ?
            WHERE order_id = ?
            """,
            (release_id, release_until, recorded_at, oid),
        )
        conn.execute(
            "UPDATE ledger_entries SET funds_effect = 'RELEASED' WHERE order_id = ? AND funds_effect = 'PENDING'",
            (oid,),
        )
        return repaid_by_entity

    # -------------------- #10 担保期满待结算资金释放 --------------------
    def release_settlements(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        release_id = str(payload.get("release_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        release_until = str(payload.get("release_until") or "").strip()
        recorded_at = str(payload.get("recorded_at") or release_until).strip()

        if not release_id or not country or not release_until:
            return 400, {"ok": False, "error": "INVALID_RELEASE_PAYLOAD"}
        try:
            parse_iso_dt(release_until)
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT released_orders_count FROM settlement_releases WHERE release_id = ?",
                (release_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "release_id": release_id,
                    "released_orders_count": int(existing["released_orders_count"]),
                }

            pending_orders = conn.execute(
                """
                SELECT order_id, settlement_currency, currency_decimals, occurred_at, settlement_delay_days
                FROM orders
                WHERE country = ? AND funds_stage = 'PENDING' AND status IN ('COMPLETED', 'CANCELLED')
                ORDER BY occurred_at ASC, order_id ASC
                """,
                (country,),
            ).fetchall()

            released_count = 0
            for ord_row in pending_orders:
                occ = ord_row["occurred_at"]
                if not occ:
                    continue
                delay_days = int(ord_row["settlement_delay_days"] or 0)
                maturity_ts = add_days_iso(occ, delay_days)
                if not iso_le(maturity_ts, release_until):
                    continue

                self._release_single_order_lots(conn, ord_row, release_id, release_until, recorded_at)
                released_count += 1

            conn.execute(
                """
                INSERT INTO settlement_releases (
                    release_id, country, release_until, recorded_at, released_orders_count
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (release_id, country, release_until, recorded_at, released_count),
            )
            maybe_trigger_named_fault("SETTLEMENT_RELEASE")

        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": released_count,
        }

    # -------------------- #24 穿仓欠款主动追偿冲抵 --------------------
    def clawback_debt(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        clawback_id = str(payload.get("clawback_id") or "").strip()
        merchant_id = str(payload.get("merchant_id") or "").strip()
        currency = str(payload.get("currency") or "EUR").strip().upper()
        recorded_at = str(payload.get("recorded_at") or "").strip()

        if not clawback_id or not merchant_id or not currency or not recorded_at:
            return 400, {"ok": False, "error": "INVALID_CLAWBACK_PAYLOAD"}
        try:
            parse_iso_dt(recorded_at)
        except Exception:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP"}

        with self.db.transaction(immediate=True) as conn:
            existing = conn.execute(
                "SELECT recovered_amount, remaining_debt FROM debt_clawbacks WHERE clawback_id = ?",
                (clawback_id,),
            ).fetchone()
            if existing:
                return 200, {
                    "ok": True,
                    "clawback_id": clawback_id,
                    "merchant_id": merchant_id,
                    "recovered_amount": existing["recovered_amount"],
                    "remaining_debt": existing["remaining_debt"],
                }

            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)
            state = self.ensure_account_row(conn, merchant_id, currency, decimals)
            initial_debt = state["debt_balance"]

            if state["debt_balance"] > zero:
                avail_s = max(
                    zero,
                    quantize_amt(state["settled_balance"] - state["frozen_balance"], decimals),
                )
                repay_s = min(state["debt_balance"], avail_s)
                if repay_s > zero:
                    state["settled_balance"] = quantize_amt(state["settled_balance"] - repay_s, decimals)
                    state["debt_balance"] = quantize_amt(state["debt_balance"] - repay_s, decimals)
                    self.save_account_and_movement(
                        conn,
                        merchant_id,
                        currency,
                        decimals,
                        state,
                        {
                            "settled_delta": quantize_amt(-repay_s, decimals),
                            "debt_delta": quantize_amt(-repay_s, decimals),
                        },
                        movement_type="DEBT_CLAWBACK",
                        ref_id=clawback_id,
                        occurred_at=recorded_at,
                        recorded_at=recorded_at,
                    )

            # 查找该商家当前持有的在途批次（含 ASSUME_LIABILITIES 过户承接的在途订单）
            pending_orders = conn.execute(
                """
                SELECT DISTINCT o.order_id, o.settlement_currency, o.currency_decimals, o.occurred_at, o.settlement_delay_days
                FROM orders o
                LEFT JOIN account_lots al ON al.order_id = o.order_id
                WHERE (o.merchant_id_at_occurrence = ? OR al.entity_id = ?)
                  AND o.settlement_currency = ?
                  AND o.funds_stage = 'PENDING'
                  AND o.status IN ('COMPLETED', 'CANCELLED')
                ORDER BY o.occurred_at ASC, o.order_id ASC
                """,
                (merchant_id, merchant_id, currency),
            ).fetchall()

            for ord_row in pending_orders:
                occ = ord_row["occurred_at"]
                if not occ:
                    continue
                delay_days = int(ord_row["settlement_delay_days"] or 0)
                maturity_ts = add_days_iso(occ, delay_days)
                if not iso_le(maturity_ts, recorded_at):
                    continue
                self._release_single_order_lots(conn, ord_row, clawback_id, recorded_at, recorded_at)

            final_state = self.ensure_account_row(conn, merchant_id, currency, decimals)
            remaining_debt = final_state["debt_balance"]
            recovered_amount = max(zero, quantize_amt(initial_debt - remaining_debt, decimals))

            conn.execute(
                """
                INSERT INTO debt_clawbacks (
                    clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    clawback_id,
                    merchant_id,
                    currency,
                    fmt_amt(recovered_amount, decimals),
                    fmt_amt(remaining_debt, decimals),
                    recorded_at,
                ),
            )
            maybe_trigger_named_fault("DEBT_CLAWBACK")

        return 200, {
            "ok": True,
            "clawback_id": clawback_id,
            "merchant_id": merchant_id,
            "recovered_amount": fmt_amt(recovered_amount, decimals),
            "remaining_debt": fmt_amt(remaining_debt, decimals),
        }

    # -------------------- #11 实体多资金池账户查询 --------------------
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict[str, Any]]:
        currency = (query.get("currency") or "EUR").strip().upper()
        as_of = (query.get("as_of") or "").strip() or None
        if as_of:
            try:
                parse_iso_dt(as_of)
            except Exception:
                return 400, {"ok": False, "error": "INVALID_AS_OF"}

        conn = self.db.connect()
        try:
            actor_id = get_actor_id()
            if not self.org_service.check_actor_can_access_entity(conn, actor_id, entity_id, as_of=as_of):
                return 403, {"ok": False, "error": "FORBIDDEN"}

            decimals = self.org_service.get_currency_decimals(conn, currency)
            zero = quantize_amt(Decimal("0"), decimals)

            if as_of is None:
                row = conn.execute(
                    "SELECT * FROM accounts WHERE entity_id = ? AND currency = ?",
                    (entity_id, currency),
                ).fetchone()
                if not row:
                    pending_b = settled_b = frozen_b = debt_b = withdrawn_b = pending_w_b = zero
                else:
                    pending_b = quantize_amt(to_dec(row["pending_balance"]) or zero, decimals)
                    settled_b = quantize_amt(to_dec(row["settled_balance"]) or zero, decimals)
                    frozen_b = quantize_amt(to_dec(row["frozen_balance"]) or zero, decimals)
                    debt_b = quantize_amt(to_dec(row["debt_balance"]) or zero, decimals)
                    withdrawn_b = quantize_amt(to_dec(row["withdrawn_total"]) or zero, decimals)
                    pending_w_b = quantize_amt(to_dec(row["pending_withdrawal"]) or zero, decimals)
            else:
                movs = conn.execute(
                    """
                    SELECT pending_delta, settled_delta, frozen_delta, debt_delta,
                           withdrawn_delta, pending_withdrawal_delta, occurred_at, recorded_at
                    FROM account_movements
                    WHERE entity_id = ? AND currency = ?
                    ORDER BY seq_id ASC
                    """,
                    (entity_id, currency),
                ).fetchall()
                pending_b = settled_b = frozen_b = debt_b = withdrawn_b = pending_w_b = zero
                for m in movs:
                    if not iso_le(m["recorded_at"], as_of) or not iso_le(m["occurred_at"], as_of):
                        continue
                    pending_b = quantize_amt(pending_b + (to_dec(m["pending_delta"]) or zero), decimals)
                    settled_b = quantize_amt(settled_b + (to_dec(m["settled_delta"]) or zero), decimals)
                    frozen_b = quantize_amt(frozen_b + (to_dec(m["frozen_delta"]) or zero), decimals)
                    debt_b = quantize_amt(debt_b + (to_dec(m["debt_delta"]) or zero), decimals)
                    withdrawn_b = quantize_amt(withdrawn_b + (to_dec(m["withdrawn_delta"]) or zero), decimals)
                    pending_w_b = quantize_amt(pending_w_b + (to_dec(m["pending_withdrawal_delta"]) or zero), decimals)

            avail_b = max(zero, quantize_amt(settled_b - frozen_b - debt_b, decimals))
            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": as_of,
                "pending_balance": fmt_amt(pending_b, decimals),
                "settled_balance": fmt_amt(settled_b, decimals),
                "frozen_balance": fmt_amt(frozen_b, decimals),
                "debt_balance": fmt_amt(debt_b, decimals),
                "withdrawn_total": fmt_amt(withdrawn_b, decimals),
                "pending_withdrawal": fmt_amt(pending_w_b, decimals),
                "available_balance": fmt_amt(avail_b, decimals),
            }
        finally:
            conn.close()
