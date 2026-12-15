# -*- coding: utf-8 -*-
"""五方守恒总账分录、T+N 资金释放与多资金池余额查询（含 as_of 时点重放）。"""
from __future__ import annotations

from decimal import Decimal
import json
import sqlite3
import uuid

from db import check_stage_fault
from money import ZERO, fmt_amount, quantize_amount
from orgs import OrgService
from rules import RuleService
from time_utils import add_days_utc_key, now_utc_iso, period_of, to_utc_key


def _apply_balance_state(
    state: dict[str, Decimal],
    pending_delta: Decimal,
    settled_delta: Decimal,
    frozen_delta: Decimal,
    debt_delta: Decimal,
    withdrawn_delta: Decimal,
    pending_withdrawal_delta: Decimal,
) -> None:
    """统一的状态转移：净已结算资金（settled - withdrawn - pending_withdrawal）跌破 0 转入欠款，后续正值先冲抵欠款。"""
    state["pending"] += pending_delta
    state["settled"] += settled_delta
    state["frozen"] += frozen_delta
    state["debt"] += debt_delta
    state["withdrawn"] += withdrawn_delta
    state["pending_withdrawal"] += pending_withdrawal_delta

    net_free_settled = state["settled"] - state["withdrawn"] - state["pending_withdrawal"]
    if net_free_settled < ZERO:
        deficit = -net_free_settled
        state["debt"] += deficit
        state["settled"] += deficit
    elif state["debt"] > ZERO and net_free_settled > ZERO:
        offset = min(state["debt"], net_free_settled)
        state["debt"] -= offset
        state["settled"] -= offset


def _next_month(period: str) -> str:
    year_s, month_s = period.split("-")
    y, m = int(year_s), int(month_s)
    if m == 12:
        return f"{y + 1:04d}-01"
    return f"{y:04d}-{m + 1:02d}"


class LedgerService:
    def __init__(self, orgs: OrgService, rules: RuleService) -> None:
        self.orgs = orgs
        self.rules = rules

    def infer_country(
        self,
        conn: sqlite3.Connection,
        order_id: str | None = None,
        merchant_id: str | None = None,
        entity_id: str | None = None,
        currency: str | None = None,
    ) -> str:
        if order_id:
            row = conn.execute("SELECT country FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if row:
                return row["country"]
        for eid in (merchant_id, entity_id):
            if eid:
                row = conn.execute(
                    "SELECT country FROM org_versions WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
                    (eid,),
                ).fetchone()
                if row and row["country"] != "GLOBAL":
                    return row["country"]
                row_r = conn.execute(
                    "SELECT country FROM rider_versions WHERE rider_id = ? ORDER BY seq DESC LIMIT 1",
                    (eid,),
                ).fetchone()
                if row_r and row_r["country"] != "GLOBAL":
                    return row_r["country"]
        if currency:
            row_c = conn.execute(
                "SELECT country FROM rules WHERE settlement_currency = ? ORDER BY seq DESC LIMIT 1",
                (currency.upper(),),
            ).fetchone()
            if row_c:
                return row_c["country"]
        return "GLOBAL"

    def resolve_open_period(
        self,
        conn: sqlite3.Connection,
        country: str,
        occurred_at: str,
        recorded_at: str,
    ) -> str:
        """从 max(自然归属月, 系统记录月) 起自动顺延寻找该国第一个未关账会计期间。"""
        p1 = period_of(occurred_at)
        p2 = period_of(recorded_at)
        candidate = max(p1, p2)
        rows = conn.execute(
            "SELECT period FROM closed_periods WHERE country = ?",
            (country.upper(),),
        ).fetchall()
        closed = {r["period"] for r in rows}
        while candidate in closed:
            candidate = _next_month(candidate)
        return candidate

    def record_ledger_entry(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        entry_type: str,
        currency: str,
        decimals: int,
        merchant_id: str | None,
        agent_id: str | None,
        rider_id: str | None,
        merchant_delta: Decimal,
        platform_delta: Decimal,
        agent_delta: Decimal,
        rider_delta: Decimal,
        tax_delta: Decimal,
        customer_cash_delta: Decimal,
        occurred_at: str,
        recorded_at: str,
        explanation: str,
        meta: dict | None = None,
        country: str | None = None,
        period_override: str | None = None,
    ) -> str:
        five_sum = merchant_delta + platform_delta + agent_delta + rider_delta + tax_delta
        if quantize_amount(five_sum, decimals) != quantize_amount(customer_cash_delta, decimals):
            raise RuntimeError(
                f"五方分账守恒校验失败: order={order_id}, sum={five_sum}, cash={customer_cash_delta}"
            )

        entry_id = f"LE_{uuid.uuid4().hex[:12].upper()}"
        eff_country = (country or self.infer_country(conn, order_id=order_id, merchant_id=merchant_id, entity_id=rider_id, currency=currency)).upper()
        period = period_override or self.resolve_open_period(conn, eff_country, occurred_at, recorded_at)
        occ_utc = to_utc_key(occurred_at)
        rec_utc = to_utc_key(recorded_at)

        conn.execute(
            """
            INSERT INTO ledger_entries(
                entry_id, order_id, entry_type, country, period, currency,
                merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                occurred_at, occurred_at_utc, recorded_at, recorded_at_utc,
                explanation, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                order_id,
                entry_type,
                eff_country,
                period,
                currency,
                merchant_id,
                agent_id,
                rider_id,
                fmt_amount(merchant_delta, decimals),
                fmt_amount(platform_delta, decimals),
                fmt_amount(agent_delta, decimals),
                fmt_amount(rider_delta, decimals),
                fmt_amount(tax_delta, decimals),
                fmt_amount(customer_cash_delta, decimals),
                occurred_at,
                occ_utc,
                recorded_at,
                rec_utc,
                explanation,
                json.dumps(meta or {}, ensure_ascii=False),
            ),
        )
        return entry_id

    def post_movement(
        self,
        conn: sqlite3.Connection,
        *,
        entity_id: str,
        currency: str,
        decimals: int,
        movement_type: str,
        pending_delta: Decimal = ZERO,
        settled_delta: Decimal = ZERO,
        frozen_delta: Decimal = ZERO,
        debt_delta: Decimal = ZERO,
        withdrawn_delta: Decimal = ZERO,
        pending_withdrawal_delta: Decimal = ZERO,
        ref_type: str,
        ref_id: str,
        occurred_at: str,
        recorded_at: str,
    ) -> None:
        if (
            pending_delta == ZERO
            and settled_delta == ZERO
            and frozen_delta == ZERO
            and debt_delta == ZERO
            and withdrawn_delta == ZERO
            and pending_withdrawal_delta == ZERO
        ):
            return

        occ_utc = to_utc_key(occurred_at)
        rec_utc = to_utc_key(recorded_at)

        conn.execute(
            """
            INSERT INTO account_movements(
                entity_id, currency, movement_type,
                pending_delta, settled_delta, frozen_delta, debt_delta,
                withdrawn_delta, pending_withdrawal_delta,
                ref_type, ref_id, occurred_at, occurred_at_utc, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entity_id,
                currency,
                movement_type,
                fmt_amount(pending_delta, decimals),
                fmt_amount(settled_delta, decimals),
                fmt_amount(frozen_delta, decimals),
                fmt_amount(debt_delta, decimals),
                fmt_amount(withdrawn_delta, decimals),
                fmt_amount(pending_withdrawal_delta, decimals),
                ref_type,
                ref_id,
                occurred_at,
                occ_utc,
                recorded_at,
                rec_utc,
            ),
        )

        row = conn.execute(
            """
            SELECT pending_balance, settled_balance, frozen_balance,
                   debt_balance, withdrawn_total, pending_withdrawal
            FROM account_balances
            WHERE entity_id = ? AND currency = ?
            """,
            (entity_id, currency),
        ).fetchone()

        if row:
            state = {
                "pending": Decimal(row["pending_balance"]),
                "settled": Decimal(row["settled_balance"]),
                "frozen": Decimal(row["frozen_balance"]),
                "debt": Decimal(row["debt_balance"]),
                "withdrawn": Decimal(row["withdrawn_total"]),
                "pending_withdrawal": Decimal(row["pending_withdrawal"]),
            }
        else:
            state = {
                "pending": ZERO,
                "settled": ZERO,
                "frozen": ZERO,
                "debt": ZERO,
                "withdrawn": ZERO,
                "pending_withdrawal": ZERO,
            }

        _apply_balance_state(
            state,
            pending_delta,
            settled_delta,
            frozen_delta,
            debt_delta,
            withdrawn_delta,
            pending_withdrawal_delta,
        )

        conn.execute(
            """
            INSERT INTO account_balances(
                entity_id, currency, pending_balance, settled_balance,
                frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(entity_id, currency) DO UPDATE SET
                pending_balance = excluded.pending_balance,
                settled_balance = excluded.settled_balance,
                frozen_balance = excluded.frozen_balance,
                debt_balance = excluded.debt_balance,
                withdrawn_total = excluded.withdrawn_total,
                pending_withdrawal = excluded.pending_withdrawal
            """,
            (
                entity_id,
                currency,
                fmt_amount(state["pending"], decimals),
                fmt_amount(state["settled"], decimals),
                fmt_amount(state["frozen"], decimals),
                fmt_amount(state["debt"], decimals),
                fmt_amount(state["withdrawn"], decimals),
                fmt_amount(state["pending_withdrawal"], decimals),
            ),
        )

    def release_single_order_locked(
        self,
        conn: sqlite3.Connection,
        *,
        ord_row: sqlite3.Row,
        currency: str,
        decimals: int,
        release_id: str,
        released_at: str,
        recorded_at: str,
    ) -> dict[str, Decimal]:
        """将单笔 PENDING 订单剩余待结算余额全部结转至 settled_balance。"""
        order_id = ord_row["order_id"]
        released_at_utc = to_utc_key(released_at)
        recorded_at_utc = to_utc_key(recorded_at)

        # 精确汇总该订单尚未释放的各账户 pending_delta（兼容在途期间部分退款/配送调整）
        mv_rows = conn.execute(
            """
            SELECT entity_id, pending_delta
            FROM account_movements
            WHERE ref_type = 'ORDER' AND ref_id = ? AND currency = ?
            """,
            (order_id, currency),
        ).fetchall()

        pending_by_entity: dict[str, Decimal] = {}
        for mv in mv_rows:
            eid = mv["entity_id"]
            pending_by_entity[eid] = pending_by_entity.get(eid, ZERO) + Decimal(mv["pending_delta"])

        for entity_id, amt in pending_by_entity.items():
            amt_q = quantize_amount(amt, decimals)
            if amt_q != ZERO:
                self.post_movement(
                    conn,
                    entity_id=entity_id,
                    currency=currency,
                    decimals=decimals,
                    movement_type="RELEASE",
                    pending_delta=-amt_q,
                    settled_delta=amt_q,
                    ref_type="RELEASE",
                    ref_id=f"{release_id}:{order_id}",
                    occurred_at=released_at,
                    recorded_at=recorded_at,
                )

        conn.execute(
            """
            UPDATE orders
            SET funds_stage = 'RELEASED',
                release_id = ?,
                released_at = ?,
                released_at_utc = ?,
                release_recorded_at = ?,
                release_recorded_at_utc = ?
            WHERE order_id = ?
            """,
            (
                release_id,
                released_at,
                released_at_utc,
                recorded_at,
                recorded_at_utc,
                order_id,
            ),
        )
        return pending_by_entity

    def release_settlements(self, conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
        release_id = str(payload.get("release_id") or "").strip()
        country = payload.get("country")
        if country is not None:
            country = str(country).strip().upper() or None
        release_until = str(payload.get("release_until") or now_utc_iso()).strip()
        recorded_at = str(payload.get("recorded_at") or now_utc_iso()).strip()

        if not release_id:
            return 400, {"ok": False, "error": "MISSING_RELEASE_ID"}

        try:
            release_until_utc = to_utc_key(release_until)
            recorded_at_utc = to_utc_key(recorded_at)
        except ValueError as exc:
            return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

        existing = conn.execute(
            "SELECT release_id, released_orders_count FROM settlement_releases WHERE release_id = ?",
            (release_id,),
        ).fetchone()
        if existing:
            return 200, {
                "ok": True,
                "release_id": existing["release_id"],
                "released_orders_count": int(existing["released_orders_count"]),
            }

        clauses = ["funds_stage = 'PENDING'", "status IN ('COMPLETED', 'CANCELLED')"]
        params: list[str] = []
        if country:
            clauses.append("country = ?")
            params.append(country)

        candidates = conn.execute(
            f"""
            SELECT order_id, country, settlement_currency, settlement_delay_days,
                   merchant_id_at_occ, agent_id_at_occ, rider_id, splits_json, occurred_at
            FROM orders
            WHERE {' AND '.join(clauses)}
            ORDER BY occurred_at_utc ASC, order_id ASC
            """,
            params,
        ).fetchall()

        released_count = 0
        for idx, ord_row in enumerate(candidates):
            delay_days = int(ord_row["settlement_delay_days"] or 0)
            eligible_utc = add_days_utc_key(ord_row["occurred_at"], delay_days)
            if eligible_utc > release_until_utc:
                continue

            if idx > 0 or released_count == 0:
                check_stage_fault("FAIL_MID_SETTLEMENT")

            ccy = ord_row["settlement_currency"]
            decimals = self.rules.get_currency_decimals(conn, ccy)
            self.release_single_order_locked(
                conn,
                ord_row=ord_row,
                currency=ccy,
                decimals=decimals,
                release_id=release_id,
                released_at=release_until,
                recorded_at=recorded_at,
            )
            released_count += 1

        check_stage_fault("FAIL_MID_SETTLEMENT")

        conn.execute(
            """
            INSERT INTO settlement_releases(
                release_id, country, release_until, release_until_utc,
                released_orders_count, recorded_at, recorded_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                release_id,
                country,
                release_until,
                release_until_utc,
                released_count,
                recorded_at,
                recorded_at_utc,
            ),
        )
        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": released_count,
        }

    def _infer_entity_currency(self, conn: sqlite3.Connection, entity_id: str) -> str:
        row = conn.execute(
            "SELECT currency FROM account_balances WHERE entity_id = ? LIMIT 1",
            (entity_id,),
        ).fetchone()
        if row:
            return row["currency"]
        org = conn.execute(
            "SELECT country FROM org_versions WHERE node_id = ? ORDER BY seq DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if org:
            r = conn.execute(
                "SELECT settlement_currency FROM rules WHERE country = ? ORDER BY seq DESC LIMIT 1",
                (org["country"],),
            ).fetchone()
            if r:
                return r["settlement_currency"]
        rider = conn.execute(
            "SELECT country FROM rider_versions WHERE rider_id = ? ORDER BY seq DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
        if rider:
            r = conn.execute(
                "SELECT settlement_currency FROM rules WHERE country = ? ORDER BY seq DESC LIMIT 1",
                (rider["country"],),
            ).fetchone()
            if r:
                return r["settlement_currency"]
        return "EUR"

    def get_account_balance(
        self, conn: sqlite3.Connection, entity_id: str, query: dict[str, str]
    ) -> tuple[int, dict]:
        if not self.orgs.authorize_entity_access(conn, entity_id):
            return 403, {"ok": False, "error": "FORBIDDEN"}

        currency = (query.get("currency") or "").strip().upper()
        if not currency:
            currency = self._infer_entity_currency(conn, entity_id)
        decimals = self.rules.get_currency_decimals(conn, currency)

        as_of = query.get("as_of")
        if as_of:
            try:
                as_of_utc = to_utc_key(as_of)
            except ValueError as exc:
                return 400, {"ok": False, "error": "INVALID_TIMESTAMP", "detail": str(exc)}

            rows = conn.execute(
                """
                SELECT pending_delta, settled_delta, frozen_delta,
                       debt_delta, withdrawn_delta, pending_withdrawal_delta
                FROM account_movements
                WHERE entity_id = ? AND currency = ? AND recorded_at_utc <= ?
                ORDER BY recorded_at_utc ASC, id ASC
                """,
                (entity_id, currency, as_of_utc),
            ).fetchall()
            state = {
                "pending": ZERO,
                "settled": ZERO,
                "frozen": ZERO,
                "debt": ZERO,
                "withdrawn": ZERO,
                "pending_withdrawal": ZERO,
            }
            for r in rows:
                _apply_balance_state(
                    state,
                    Decimal(r["pending_delta"]),
                    Decimal(r["settled_delta"]),
                    Decimal(r["frozen_delta"]),
                    Decimal(r["debt_delta"]),
                    Decimal(r["withdrawn_delta"]),
                    Decimal(r["pending_withdrawal_delta"]),
                )
        else:
            row = conn.execute(
                """
                SELECT pending_balance, settled_balance, frozen_balance,
                       debt_balance, withdrawn_total, pending_withdrawal
                FROM account_balances
                WHERE entity_id = ? AND currency = ?
                """,
                (entity_id, currency),
            ).fetchone()
            if row:
                state = {
                    "pending": Decimal(row["pending_balance"]),
                    "settled": Decimal(row["settled_balance"]),
                    "frozen": Decimal(row["frozen_balance"]),
                    "debt": Decimal(row["debt_balance"]),
                    "withdrawn": Decimal(row["withdrawn_total"]),
                    "pending_withdrawal": Decimal(row["pending_withdrawal"]),
                }
            else:
                state = {
                    "pending": ZERO,
                    "settled": ZERO,
                    "frozen": ZERO,
                    "debt": ZERO,
                    "withdrawn": ZERO,
                    "pending_withdrawal": ZERO,
                }

        available = max(
            ZERO,
            state["settled"] - state["withdrawn"] - state["pending_withdrawal"] - state["frozen"],
        )

        return 200, {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": as_of if as_of else None,
            "pending_balance": fmt_amount(state["pending"], decimals),
            "settled_balance": fmt_amount(state["settled"], decimals),
            "frozen_balance": fmt_amount(state["frozen"], decimals),
            "debt_balance": fmt_amount(state["debt"], decimals),
            "withdrawn_total": fmt_amount(state["withdrawn"], decimals),
            "pending_withdrawal": fmt_amount(state["pending_withdrawal"], decimals),
            "available_balance": fmt_amount(available, decimals),
        }
