# -*- coding: utf-8 -*-
"""全科目不可变总账、封账期自动顺延路由、多资金池双时间线流水与担保期批量释放服务模块（Round 3 终局版）。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import json
import sqlite3

from db import DatabaseManager, check_stage_fault
from money import (
    ZERO,
    ValidationError,
    canonical_ts,
    fmt_money,
    month_period,
    quantize_money,
    to_decimal,
)
from org_service import OrgService
from rule_service import RuleService

POOL_TO_COL = {
    "PENDING": "pending_balance",
    "SETTLED": "settled_balance",
    "FROZEN": "frozen_balance",
    "DEBT": "debt_balance",
    "WITHDRAWN": "withdrawn_total",
    "PENDING_WITHDRAWAL": "pending_withdrawal",
}

INTERNAL_ENTITIES = frozenset({"PLATFORM", "TAX", "HQ"})


@dataclass(frozen=True)
class PoolMovement:
    entity_id: str
    currency: str
    pool: str
    delta: Decimal
    ref_type: str
    ref_id: str
    occurred_at: str
    recorded_at: str


def next_month_period(period: str) -> str:
    y_str, m_str = period.split("-", 1)
    y = int(y_str)
    m = int(m_str) + 1
    if m > 12:
        y += 1
        m = 1
    return f"{y:04d}-{m:02d}"


def resolve_open_period(
    conn: sqlite3.Connection,
    country: str,
    natural_period: str,
    recorded_period: str | None = None,
) -> str:
    """会计封账硬防线：若自然归属月已关账，自动顺延路由至从 max(自然月, 记录月) 起的第一个未关账月。"""
    cc = (country or "").strip().upper()
    if not cc:
        return natural_period
    closed_rows = conn.execute(
        "SELECT period FROM closed_periods WHERE country = ?",
        (cc,),
    ).fetchall()
    closed_set = {r["period"] for r in closed_rows}
    if natural_period not in closed_set:
        return natural_period
    candidate = max(natural_period, recorded_period) if recorded_period else natural_period
    while candidate in closed_set:
        candidate = next_month_period(candidate)
    return candidate


def read_order_pending_splits(order_row: sqlite3.Row) -> dict[str, Decimal]:
    """读取订单当前尚未释放的待结算池金额（兼容 Round 1 老单无 pending_splits_json 场景）。"""
    raw = order_row["pending_splits_json"] if "pending_splits_json" in order_row.keys() else None
    src = json.loads(raw) if raw else json.loads(order_row["splits_json"] or "{}")
    return {
        "merchant_net": to_decimal(src.get("merchant_net", "0")),
        "agent_net": to_decimal(src.get("agent_net", "0")),
        "rider_net": to_decimal(src.get("rider_net", "0")),
    }


def order_pending_merchant_owner(order_row: sqlite3.Row) -> str | None:
    """获取订单当前在途待结算款的商家归属（支持 Round 3 ASSUME_LIABILITIES 承债过户）。"""
    if "pending_owner_merchant_id" in order_row.keys() and order_row["pending_owner_merchant_id"]:
        return order_row["pending_owner_merchant_id"]
    return order_row["merchant_id_at_occurrence"]


class LedgerService:
    def __init__(self, db: DatabaseManager, org_service: OrgService, rule_service: RuleService) -> None:
        self.db = db
        self.org_service = org_service
        self.rule_service = rule_service

    # -------------------- 不可变总账分录写入（内置关账期间自动顺延防线） --------------------

    def append_ledger_entry(
        self,
        conn: sqlite3.Connection,
        *,
        order_id: str,
        entry_type: str,
        period: str,
        country: str,
        currency: str,
        decimals: int,
        store_id: str,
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
        occurred_at_raw: str,
        recorded_at: str,
        recorded_at_raw: str,
        explanation: str,
        tax_breakdown_delta: dict[str, Decimal] | None = None,
    ) -> tuple[str, str]:
        """追加不可变五方分录；写入前强制校验五方守恒并路由避开已关账期间，返回 (entry_id, effective_period)。"""
        m_d = quantize_money(merchant_delta, decimals)
        p_d = quantize_money(platform_delta, decimals)
        a_d = quantize_money(agent_delta, decimals)
        r_d = quantize_money(rider_delta, decimals)
        t_d = quantize_money(tax_delta, decimals)
        c_d = quantize_money(customer_cash_delta, decimals)

        if m_d + p_d + a_d + r_d + t_d != c_d:
            raise AssertionError(
                f"Ledger entry conservation violated for {order_id}: "
                f"{m_d}+{p_d}+{a_d}+{r_d}+{t_d} != {c_d}"
            )

        rec_period = month_period(recorded_at_raw)
        effective_period = resolve_open_period(conn, country, period, rec_period)

        next_seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM ledger_entries").fetchone()[0]
        entry_id = f"LE_{int(next_seq):04d}"

        tb_dict = {k: fmt_money(v, decimals) for k, v in (tax_breakdown_delta or {}).items()}

        conn.execute(
            """
            INSERT INTO ledger_entries(
                entry_id, order_id, entry_type, period, country, currency, currency_decimals,
                store_id, merchant_id, agent_id, rider_id,
                merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, customer_cash_delta,
                occurred_at, occurred_at_raw, recorded_at, recorded_at_raw, explanation, tax_breakdown_delta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                order_id,
                entry_type,
                effective_period,
                country,
                currency,
                decimals,
                store_id,
                merchant_id,
                agent_id,
                rider_id,
                fmt_money(m_d, decimals),
                fmt_money(p_d, decimals),
                fmt_money(a_d, decimals),
                fmt_money(r_d, decimals),
                fmt_money(t_d, decimals),
                fmt_money(c_d, decimals),
                occurred_at,
                occurred_at_raw,
                recorded_at,
                recorded_at_raw,
                explanation,
                json.dumps(tb_dict, ensure_ascii=False),
            ),
        )
        return entry_id, effective_period

    # -------------------- 多资金池批量流水与物化同步 --------------------

    def load_balance_rows(
        self,
        conn: sqlite3.Connection,
        keys: set[tuple[str, str]],
    ) -> dict[tuple[str, str], dict[str, Decimal]]:
        balances: dict[tuple[str, str], dict[str, Decimal]] = {
            k: {col: ZERO for col in POOL_TO_COL.values()} for k in keys
        }
        if not keys:
            return balances

        entity_ids = sorted({k[0] for k in keys})
        currencies = sorted({k[1] for k in keys})
        e_ph = ",".join("?" for _ in entity_ids)
        c_ph = ",".join("?" for _ in currencies)
        rows = conn.execute(
            f"""
            SELECT entity_id, currency, pending_balance, settled_balance,
                   frozen_balance, debt_balance, withdrawn_total, pending_withdrawal
            FROM account_balances
            WHERE entity_id IN ({e_ph}) AND currency IN ({c_ph})
            """,
            entity_ids + currencies,
        ).fetchall()
        for r in rows:
            key = (r["entity_id"], r["currency"])
            if key in balances:
                balances[key] = {
                    "pending_balance": to_decimal(r["pending_balance"]),
                    "settled_balance": to_decimal(r["settled_balance"]),
                    "frozen_balance": to_decimal(r["frozen_balance"]),
                    "debt_balance": to_decimal(r["debt_balance"]),
                    "withdrawn_total": to_decimal(r["withdrawn_total"]),
                    "pending_withdrawal": to_decimal(r["pending_withdrawal"]),
                }
        return balances

    def plan_settled_delta(
        self,
        *,
        entity_id: str,
        currency: str,
        amount: Decimal,
        ref_type: str,
        ref_id: str,
        occurred_at: str,
        recorded_at: str,
        running_balances: dict[tuple[str, str], dict[str, Decimal]],
    ) -> list[PoolMovement]:
        """将已结算池变动（正向优先冲抵欠款；负向扣除未提现净结余，穿仓缺口计入 debt_balance）转为池流水。"""
        if amount == ZERO:
            return []
        key = (entity_id, currency)
        bal = running_balances.setdefault(key, {col: ZERO for col in POOL_TO_COL.values()})
        movements: list[PoolMovement] = []

        if entity_id in INTERNAL_ENTITIES:
            bal["settled_balance"] += amount
            movements.append(
                PoolMovement(entity_id, currency, "SETTLED", amount, ref_type, ref_id, occurred_at, recorded_at)
            )
            return movements

        if amount > ZERO:
            debt = bal["debt_balance"]
            if debt > ZERO:
                repay = min(amount, debt)
                bal["debt_balance"] -= repay
                movements.append(
                    PoolMovement(entity_id, currency, "DEBT", -repay, "DEBT_OFFSET", ref_id, occurred_at, recorded_at)
                )
                rem = amount - repay
                if rem > ZERO:
                    bal["settled_balance"] += rem
                    movements.append(
                        PoolMovement(entity_id, currency, "SETTLED", rem, ref_type, ref_id, occurred_at, recorded_at)
                    )
            else:
                bal["settled_balance"] += amount
                movements.append(
                    PoolMovement(entity_id, currency, "SETTLED", amount, ref_type, ref_id, occurred_at, recorded_at)
                )
        else:
            debit = -amount
            # 已释放净结余（扣除已提现、提现中本金后）跌破 0 时，缺口计入 debt_balance
            net_unwithdrawn = max(
                ZERO,
                bal["settled_balance"] - bal["withdrawn_total"] - bal["pending_withdrawal"],
            )
            if net_unwithdrawn >= debit:
                bal["settled_balance"] -= debit
                movements.append(
                    PoolMovement(entity_id, currency, "SETTLED", -debit, ref_type, ref_id, occurred_at, recorded_at)
                )
            else:
                if net_unwithdrawn > ZERO:
                    bal["settled_balance"] -= net_unwithdrawn
                    movements.append(
                        PoolMovement(
                            entity_id, currency, "SETTLED", -net_unwithdrawn, ref_type, ref_id, occurred_at, recorded_at
                        )
                    )
                shortfall = debit - net_unwithdrawn
                bal["debt_balance"] += shortfall
                movements.append(
                    PoolMovement(
                        entity_id, currency, "DEBT", shortfall, "DEBT_SHORTFALL", ref_id, occurred_at, recorded_at
                    )
                )
        return movements

    def apply_movements_batch(
        self,
        conn: sqlite3.Connection,
        movements: list[PoolMovement],
        preloaded_balances: dict[tuple[str, str], dict[str, Decimal]] | None = None,
        already_updated_in_memory: bool = False,
    ) -> None:
        non_zero = [m for m in movements if m.delta != ZERO]
        if not non_zero:
            return

        keys = {(m.entity_id, m.currency) for m in non_zero}
        balances = preloaded_balances if preloaded_balances is not None else self.load_balance_rows(conn, keys)

        if not already_updated_in_memory:
            for m in non_zero:
                col = POOL_TO_COL[m.pool]
                bal = balances.setdefault((m.entity_id, m.currency), {c: ZERO for c in POOL_TO_COL.values()})
                bal[col] += m.delta

        conn.executemany(
            """
            INSERT INTO account_movements(
                entity_id, currency, pool, delta, ref_type, ref_id, occurred_at, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    m.entity_id,
                    m.currency,
                    m.pool,
                    format(m.delta, "f"),
                    m.ref_type,
                    m.ref_id,
                    m.occurred_at,
                    m.recorded_at,
                )
                for m in non_zero
            ],
        )

        upsert_rows = []
        for ent_id, ccy in sorted(keys):
            bal = balances[(ent_id, ccy)]
            upsert_rows.append(
                (
                    ent_id,
                    ccy,
                    format(bal["pending_balance"], "f"),
                    format(bal["settled_balance"], "f"),
                    format(bal["frozen_balance"], "f"),
                    format(bal["debt_balance"], "f"),
                    format(bal["withdrawn_total"], "f"),
                    format(bal["pending_withdrawal"], "f"),
                )
            )
        conn.executemany(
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
            upsert_rows,
        )

    # -------------------- #10 担保期满待结算资金释放 --------------------

    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = (payload.get("release_id") or "").strip()
        release_until_raw = payload.get("release_until")
        if not release_id or not release_until_raw:
            raise ValidationError("release_id and release_until are required")

        country = payload.get("country")
        country_code = str(country).strip().upper() if country else None
        release_until_ts = canonical_ts(release_until_raw, "release_until")
        rec_raw = payload.get("recorded_at") or release_until_raw
        rec_ts = canonical_ts(rec_raw, "recorded_at")

        with self.db.transaction(immediate=True) as conn:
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

            clauses = [
                "funds_stage = 'PENDING'",
                "status IN ('COMPLETED', 'CANCELLED')",
                "release_eligible_at IS NOT NULL",
                "release_eligible_at <= ?",
            ]
            params: list[str] = [release_until_ts]
            if country_code:
                clauses.append("country = ?")
                params.append(country_code)

            orders = conn.execute(
                f"""
                SELECT order_id, settlement_currency, currency_decimals,
                       merchant_id_at_occurrence, pending_owner_merchant_id,
                       agent_id_at_occurrence, rider_id_at_occurrence,
                       splits_json, pending_splits_json
                FROM orders
                WHERE {' AND '.join(clauses)}
                ORDER BY settled_at ASC, order_id ASC
                """,
                params,
            ).fetchall()

            if not orders:
                conn.execute(
                    """
                    INSERT INTO settlement_releases(
                        release_id, country, release_until, release_until_raw,
                        recorded_at, recorded_at_raw, released_orders_count
                    ) VALUES (?, ?, ?, ?, ?, ?, 0)
                    """,
                    (release_id, country_code, release_until_ts, release_until_raw, rec_ts, rec_raw),
                )
                return 200, {"ok": True, "release_id": release_id, "released_orders_count": 0}

            affected_keys: set[tuple[str, str]] = set()
            order_plans: list[tuple[str, str, int, list[tuple[str, Decimal]]]] = []
            for o in orders:
                ccy = o["settlement_currency"]
                dec = int(o["currency_decimals"]) if o["currency_decimals"] is not None else 2
                pending_splits = read_order_pending_splits(o)
                merch_owner = order_pending_merchant_owner(o)
                party_amounts: list[tuple[str, Decimal]] = []
                for ent_id, key_name in (
                    (merch_owner, "merchant_net"),
                    (o["agent_id_at_occurrence"], "agent_net"),
                    (o["rider_id_at_occurrence"], "rider_net"),
                ):
                    if ent_id:
                        amt = pending_splits.get(key_name, ZERO)
                        if amt != ZERO:
                            party_amounts.append((ent_id, amt))
                            affected_keys.add((ent_id, ccy))
                order_plans.append((o["order_id"], ccy, dec, party_amounts))

            running_balances = self.load_balance_rows(conn, affected_keys)
            movements: list[PoolMovement] = []
            released_ids: list[str] = []

            for oid, ccy, _dec, party_amounts in order_plans:
                released_ids.append(oid)
                ref_id = f"{release_id}:{oid}"
                for ent_id, amt in party_amounts:
                    bal = running_balances[(ent_id, ccy)]
                    bal["pending_balance"] -= amt
                    movements.append(
                        PoolMovement(
                            ent_id, ccy, "PENDING", -amt, "SETTLEMENT_RELEASE", ref_id, release_until_ts, rec_ts
                        )
                    )
                    movements.extend(
                        self.plan_settled_delta(
                            entity_id=ent_id,
                            currency=ccy,
                            amount=amt,
                            ref_type="SETTLEMENT_RELEASE",
                            ref_id=ref_id,
                            occurred_at=release_until_ts,
                            recorded_at=rec_ts,
                            running_balances=running_balances,
                        )
                    )

            zero_pending_json = json.dumps({"merchant_net": "0", "agent_net": "0", "rider_net": "0"})
            ph = ",".join("?" for _ in released_ids)
            conn.execute(
                f"""
                UPDATE orders
                SET funds_stage = 'RELEASED',
                    pending_splits_json = ?,
                    release_id = ?,
                    released_at = ?,
                    released_recorded_at = ?
                WHERE order_id IN ({ph})
                """,
                [zero_pending_json, release_id, release_until_ts, rec_ts] + released_ids,
            )

            check_stage_fault("FAIL_MID_RELEASE")

            self.apply_movements_batch(
                conn,
                movements,
                preloaded_balances=running_balances,
                already_updated_in_memory=True,
            )

            conn.execute(
                """
                INSERT INTO settlement_releases(
                    release_id, country, release_until, release_until_raw,
                    recorded_at, recorded_at_raw, released_orders_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (release_id, country_code, release_until_ts, release_until_raw, rec_ts, rec_raw, len(released_ids)),
            )

        return 200, {
            "ok": True,
            "release_id": release_id,
            "released_orders_count": len(released_ids),
        }

    # -------------------- 内部余额读取（支持 as_of） --------------------

    @staticmethod
    def compute_available_balance(bals: dict[str, Decimal]) -> Decimal:
        if bals["debt_balance"] > ZERO:
            return ZERO
        return max(
            ZERO,
            bals["settled_balance"]
            - bals["frozen_balance"]
            - bals["withdrawn_total"]
            - bals["pending_withdrawal"],
        )

    def read_entity_balances(
        self,
        conn: sqlite3.Connection,
        entity_id: str,
        currency: str,
        as_of_ts: str | None = None,
    ) -> dict[str, Decimal]:
        if as_of_ts is None:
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
                return {
                    "pending_balance": to_decimal(row["pending_balance"]),
                    "settled_balance": to_decimal(row["settled_balance"]),
                    "frozen_balance": to_decimal(row["frozen_balance"]),
                    "debt_balance": to_decimal(row["debt_balance"]),
                    "withdrawn_total": to_decimal(row["withdrawn_total"]),
                    "pending_withdrawal": to_decimal(row["pending_withdrawal"]),
                }
            return {col: ZERO for col in POOL_TO_COL.values()}

        totals = {col: ZERO for col in POOL_TO_COL.values()}
        rows = conn.execute(
            """
            SELECT pool, delta FROM account_movements
            WHERE entity_id = ? AND currency = ? AND recorded_at <= ?
            """,
            (entity_id, currency, as_of_ts),
        ).fetchall()
        for r in rows:
            col = POOL_TO_COL.get(r["pool"])
            if col:
                totals[col] += to_decimal(r["delta"])
        return totals

    # -------------------- #11 实体多资金池账户查询 --------------------

    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        entity_id = (entity_id or "").strip()
        currency = (query.get("currency") or "").strip().upper()
        if not entity_id or not currency:
            raise ValidationError("entity_id and currency are required")
        as_of_raw = query.get("as_of")
        as_of_ts = canonical_ts(as_of_raw, "as_of") if as_of_raw else None

        with self.db.read_connection() as conn:
            self.org_service.check_entity_access(conn, entity_id, as_of_ts=as_of_ts)
            decimals = self.rule_service.get_currency_decimals(conn, currency)
            bals = self.read_entity_balances(conn, entity_id, currency, as_of_ts=as_of_ts)
            available = self.compute_available_balance(bals)

            return 200, {
                "ok": True,
                "entity_id": entity_id,
                "currency": currency,
                "as_of": as_of_raw if as_of_raw else None,
                "pending_balance": fmt_money(bals["pending_balance"], decimals),
                "settled_balance": fmt_money(bals["settled_balance"], decimals),
                "frozen_balance": fmt_money(bals["frozen_balance"], decimals),
                "debt_balance": fmt_money(bals["debt_balance"], decimals),
                "withdrawn_total": fmt_money(bals["withdrawn_total"], decimals),
                "pending_withdrawal": fmt_money(bals["pending_withdrawal"], decimals),
                "available_balance": fmt_money(available, decimals),
            }
