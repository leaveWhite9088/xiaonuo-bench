# -*- coding: utf-8 -*-
"""总账、账户多资金池与 T+N 担保释放。"""
from __future__ import annotations

from datetime import timedelta

from common import (ApiError, add_months, dumps, loads, max_period, month_of, now_iso,
                    parse_time, try_parse_time)
from db import DatabaseManager, check_stage_fault
from money import ZERO, dec, fmt, quant


def resolve_ledger_period(conn, country: str | None, occurred_at: str, recorded_at: str) -> str | None:
    """自然归属月若已关账，则顺延到 max(自然月, 系统记录月) 起的第一个未关账期间。"""
    natural = month_of(occurred_at)
    system = month_of(recorded_at) or natural
    start = max_period(natural, system)
    if not country or not start:
        return start
    period = start
    for _ in range(240):
        row = conn.execute("SELECT 1 FROM closed_periods WHERE country=? AND period=?",
                           (country, period)).fetchone()
        if row is None:
            return period
        period = add_months(period, 1)
    return period

PLATFORM_ENTITY = "PLATFORM"
_BUCKETS = {"PENDING", "SETTLED", "FROZEN", "DEBT", "WITHDRAWN", "PENDING_WITHDRAWAL"}


class AccountService:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # ------------------------------------------------------------------ 记账
    def record_order_entry(self, conn, order: dict, entry_type: str, splits: dict,
                           occurred_at: str, recorded_at: str, explanation: str,
                           extra: dict | None = None) -> str:
        """把一笔订单级分账写入总账，并落入各实体资金池。"""
        decimals = int(order["currency_decimals"])
        currency = order["settlement_currency"]
        seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM ledger_entries").fetchone()
        entry_id = f"LE_{int(seq_row['n']):06d}"
        country = order.get("country")
        period = resolve_ledger_period(conn, country, occurred_at, recorded_at)
        deltas = {k: dec(splits[k], k) for k in
                  ("merchant_net", "platform_net", "agent_net", "rider_net", "tax_amount", "customer_paid")}
        conn.execute(
            "INSERT INTO ledger_entries(entry_id, order_id, entry_type, period, country, currency, merchant_id, "
            "agent_id, rider_id, merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, "
            "customer_cash_delta, occurred_at, recorded_at, explanation, extra) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry_id, order["order_id"], entry_type, period, country, currency,
             order.get("merchant_id_at_occurrence"), order.get("agent_id_at_occurrence"),
             order.get("rider_id"), fmt(deltas["merchant_net"], decimals),
             fmt(deltas["platform_net"], decimals), fmt(deltas["agent_net"], decimals),
             fmt(deltas["rider_net"], decimals), fmt(deltas["tax_amount"], decimals),
             fmt(deltas["customer_paid"], decimals), occurred_at, recorded_at, explanation,
             dumps(extra or {})),
        )
        self._move_amount(conn, order.get("merchant_id_at_occurrence"), currency, "PENDING",
                          deltas["merchant_net"], order["order_id"], entry_id, None,
                          entry_type, occurred_at, recorded_at, "merchant settlement")
        self._move_amount(conn, order.get("agent_id_at_occurrence"), currency, "PENDING",
                          deltas["agent_net"], order["order_id"], entry_id, None,
                          entry_type, occurred_at, recorded_at, "agent settlement")
        self._move_amount(conn, order.get("rider_id"), currency, "PENDING",
                          deltas["rider_net"], order["order_id"], entry_id, None,
                          entry_type, occurred_at, recorded_at, "rider settlement")
        # 平台佣金与配送差额即时入账（平台自身不参与 T+N 担保）
        self._move_amount(conn, PLATFORM_ENTITY, currency, "SETTLED",
                          deltas["platform_net"], order["order_id"], entry_id, None,
                          entry_type, occurred_at, recorded_at, "platform settlement")
        return entry_id

    def record_custom_entry(self, conn, *, entry_type: str, order_id: str | None, currency: str,
                            decimals: int, occurred_at: str, recorded_at: str, explanation: str,
                            merchant_id: str | None = None, agent_id: str | None = None,
                            rider_id: str | None = None, merchant_delta=ZERO,
                            platform_delta=ZERO, agent_delta=ZERO, rider_delta=ZERO,
                            tax_delta=ZERO, customer_cash_delta=ZERO,
                            extra: dict | None = None, order_funds_stage: str | None = None,
                            country: str | None = None) -> tuple[str, dict]:
        """写非订单结算类总账分录（退款/争议/增值费/补贴/月度调整），并同步账户。

        负数扣款优先冲减该订单待结算池，其次已结算余额，不足部分转入 debt_balance。
        返回 (entry_id, {entity_id: debt_incurred})。
        """
        seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM ledger_entries").fetchone()
        entry_id = f"LE_{int(seq_row['n']):06d}"
        if not country:
            if order_id:
                row = conn.execute("SELECT country FROM orders WHERE order_id=?", (order_id,)).fetchone()
                country = row["country"] if row else None
            elif merchant_id:
                row = conn.execute(
                    "SELECT country FROM org_changes WHERE node_id=? ORDER BY effective_from DESC, id DESC LIMIT 1",
                    (merchant_id,),
                ).fetchone()
                country = row["country"] if row else None
        period = resolve_ledger_period(conn, country, occurred_at, recorded_at)
        conn.execute(
            "INSERT INTO ledger_entries(entry_id, order_id, entry_type, period, country, currency, merchant_id, "
            "agent_id, rider_id, merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta, "
            "customer_cash_delta, occurred_at, recorded_at, explanation, extra) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (entry_id, order_id or "", entry_type, period, country, currency, merchant_id, agent_id, rider_id,
             fmt(merchant_delta, decimals), fmt(platform_delta, decimals), fmt(agent_delta, decimals),
             fmt(rider_delta, decimals), fmt(tax_delta, decimals), fmt(customer_cash_delta, decimals),
             occurred_at, recorded_at, explanation, dumps(extra or {})),
        )
        debts: dict[str, object] = {}
        preferred = "PENDING" if order_funds_stage == "PENDING" else "SETTLED"
        if merchant_delta != 0:
            debts[merchant_id] = self.apply_entity_delta(
                conn, merchant_id, currency, merchant_delta, order_id, entry_id, entry_type,
                occurred_at, recorded_at, "merchant entry", preferred)
        if agent_delta != 0:
            self.apply_entity_delta(conn, agent_id, currency, agent_delta, order_id, entry_id, entry_type,
                                    occurred_at, recorded_at, "agent entry", preferred)
        if rider_delta != 0:
            self.apply_entity_delta(conn, rider_id, currency, rider_delta, order_id, entry_id, entry_type,
                                    occurred_at, recorded_at, "rider entry", preferred)
        if platform_delta != 0:
            self.apply_entity_delta(conn, PLATFORM_ENTITY, currency, platform_delta, order_id, entry_id,
                                    entry_type, occurred_at, recorded_at, "platform entry", "SETTLED")
        return entry_id, debts

    def apply_entity_delta(self, conn, entity_id: str | None, currency: str, delta,
                           order_id: str | None, entry_id: str | None, movement_type: str,
                           occurred_at: str, recorded_at: str, note: str,
                           preferred_bucket: str = "SETTLED"):
        """带穿仓保护的账户加减：负数先扣 pending/settled，缺口进 debt_balance。"""
        if not entity_id or delta == 0:
            return ZERO
        delta = dec(delta)
        if delta > 0:
            bucket = preferred_bucket if preferred_bucket in ("PENDING", "SETTLED") else "SETTLED"
            self._move_amount(conn, entity_id, currency, bucket, delta, order_id, entry_id, None,
                              movement_type, occurred_at, recorded_at, note)
            return ZERO
        remaining = -delta
        debt_incurred = ZERO
        if preferred_bucket == "PENDING":
            pending_avail = self._order_pending(conn, entity_id, currency, order_id)
            if pending_avail > 0:
                take = min(remaining, pending_avail)
                self._move_amount(conn, entity_id, currency, "PENDING", -take, order_id, entry_id, None,
                                  movement_type, occurred_at, recorded_at, note + " (pending)")
                remaining -= take
        if remaining > 0:
            row = conn.execute(
                "SELECT settled_balance, frozen_balance, pending_withdrawal FROM accounts "
                "WHERE entity_id=? AND currency=?", (entity_id, currency)
            ).fetchone()
            if row is not None:
                settled = dec(row["settled_balance"])
                frozen = dec(row["frozen_balance"])
                pending_wd = dec(row["pending_withdrawal"])
                usable = settled - frozen - pending_wd
                if usable > 0:
                    take = min(remaining, usable)
                    self._move_amount(conn, entity_id, currency, "SETTLED", -take, order_id, entry_id, None,
                                      movement_type, occurred_at, recorded_at, note + " (settled)")
                    remaining -= take
            else:
                # 无账户余额，全部进欠款
                pass
        if remaining > 0:
            debt_incurred = remaining
            self._move_amount(conn, entity_id, currency, "DEBT", remaining, order_id, entry_id, None,
                              movement_type, occurred_at, recorded_at, note + " (debt)")
        return debt_incurred

    def _order_pending(self, conn, entity_id: str, currency: str, order_id: str | None):
        if not order_id:
            return ZERO
        rows = conn.execute(
            "SELECT delta FROM account_movements WHERE entity_id=? AND currency=? "
            "AND order_id=? AND bucket='PENDING'",
            (entity_id, currency, order_id),
        ).fetchall()
        total = sum((dec(r["delta"]) for r in rows), ZERO)
        return total if total > 0 else ZERO

    def repay_debt(self, conn, entity_id: str, currency: str, recorded_at: str) -> None:
        """用可用已结算余额优先冲抵穿仓欠款。"""
        row = conn.execute(
            "SELECT settled_balance, frozen_balance, pending_withdrawal, debt_balance FROM accounts "
            "WHERE entity_id=? AND currency=?", (entity_id, currency)
        ).fetchone()
        if row is None:
            return
        debt = dec(row["debt_balance"])
        if debt <= 0:
            return
        usable = dec(row["settled_balance"]) - dec(row["frozen_balance"]) - dec(row["pending_withdrawal"])
        take = min(debt, usable) if usable > 0 else ZERO
        if take > 0:
            self._move_amount(conn, entity_id, currency, "SETTLED", -take, None, None, None,
                              "DEBT_REPAY", recorded_at, recorded_at, "debt repayment")
            self._move_amount(conn, entity_id, currency, "DEBT", -take, None, None, None,
                              "DEBT_REPAY", recorded_at, recorded_at, "debt repayment")

    def _adjust(self, conn, entity_id: str | None, currency: str, column: str, delta) -> None:
        if not entity_id or delta == 0:
            return
        if column not in {"pending_balance", "settled_balance", "frozen_balance", "debt_balance",
                          "withdrawn_total", "pending_withdrawal"}:
            raise RuntimeError(f"非法账户列: {column}")
        row = conn.execute(
            "SELECT * FROM accounts WHERE entity_id=? AND currency=?", (entity_id, currency)
        ).fetchone()
        if row is None:
            current = {c: ZERO for c in ("pending_balance", "settled_balance", "frozen_balance",
                                          "debt_balance", "withdrawn_total", "pending_withdrawal")}
        else:
            current = {c: dec(row[c] or "0") for c in row.keys()
                       if c in ("pending_balance", "settled_balance", "frozen_balance",
                                "debt_balance", "withdrawn_total", "pending_withdrawal")}
        new_value = current.get(column, ZERO) + delta
        conn.execute(
            "INSERT INTO accounts(entity_id, currency, pending_balance, settled_balance, frozen_balance, "
            "debt_balance, withdrawn_total, pending_withdrawal, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(entity_id, currency) DO UPDATE SET "
            "pending_balance=excluded.pending_balance, settled_balance=excluded.settled_balance, "
            "frozen_balance=excluded.frozen_balance, debt_balance=excluded.debt_balance, "
            "withdrawn_total=excluded.withdrawn_total, pending_withdrawal=excluded.pending_withdrawal, "
            "updated_at=excluded.updated_at",
            (entity_id, currency, fmt(new_value if column == "pending_balance" else current.get("pending_balance", ZERO), 6),
             fmt(new_value if column == "settled_balance" else current.get("settled_balance", ZERO), 6),
             fmt(new_value if column == "frozen_balance" else current.get("frozen_balance", ZERO), 6),
             fmt(new_value if column == "debt_balance" else current.get("debt_balance", ZERO), 6),
             fmt(new_value if column == "withdrawn_total" else current.get("withdrawn_total", ZERO), 6),
             fmt(new_value if column == "pending_withdrawal" else current.get("pending_withdrawal", ZERO), 6),
             now_iso()),
        )

    def _move_amount(self, conn, entity_id: str | None, currency: str, bucket: str, delta,
                     order_id: str | None, entry_id: str | None, release_id: str | None,
                     movement_type: str, occurred_at: str, recorded_at: str, note: str) -> None:
        if not entity_id or delta == 0:
            return
        column = {"PENDING": "pending_balance", "SETTLED": "settled_balance",
                  "FROZEN": "frozen_balance", "DEBT": "debt_balance",
                  "WITHDRAWN": "withdrawn_total", "PENDING_WITHDRAWAL": "pending_withdrawal"}[bucket]
        self._adjust(conn, entity_id, currency, column, delta)
        conn.execute(
            "INSERT INTO account_movements(entity_id, currency, bucket, delta, order_id, entry_id, "
            "release_id, movement_type, occurred_at, recorded_at, note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (entity_id, currency, bucket, fmt(delta, 6), order_id, entry_id, release_id,
             movement_type, occurred_at, recorded_at, note),
        )

    # ------------------------------------------------------------------ 释放
    def release_settlements(self, payload: dict) -> tuple[int, dict]:
        release_id = str(payload.get("release_id") or "").strip()
        country = str(payload.get("country") or "").strip().upper()
        release_until = str(payload.get("release_until") or "").strip()
        recorded_at = str(payload.get("recorded_at") or now_iso())
        if not release_id or not country or not release_until:
            raise ApiError(400, "INVALID_ARGUMENT", "release_id/country/release_until 必填")
        until_dt = parse_time(release_until, "release_until")
        with self.db.transaction() as conn:
            dup = conn.execute(
                "SELECT * FROM settlement_releases WHERE release_id=?", (release_id,)
            ).fetchone()
            if dup is not None:
                return 200, {"ok": True, "release_id": release_id,
                             "released_orders_count": int(dup["released_orders_count"])}

            check_stage_fault("FAIL_MID_RELEASE")
            rows = conn.execute(
                "SELECT * FROM orders WHERE country=? AND funds_stage='PENDING' ORDER BY business_time, order_id",
                (country,),
            ).fetchall()
            released = 0
            for order_row in rows:
                order = dict(order_row)
                business_time = order.get("business_time") or order.get("completed_at") or order.get("cancelled_at")
                if not business_time:
                    continue
                try:
                    bt = parse_time(business_time)
                except ApiError:
                    continue
                delay = int(order.get("settlement_delay_days") or 0)
                if bt + timedelta(days=delay) > until_dt:
                    continue

                # 汇总该订单尚在 PENDING 池中的各实体净额并结转到 SETTLED
                pending_rows = conn.execute(
                    "SELECT entity_id, delta FROM account_movements "
                    "WHERE order_id=? AND bucket='PENDING' ORDER BY id",
                    (order["order_id"],),
                ).fetchall()
                balances: dict[str, object] = {}
                for mv in pending_rows:
                    delta = dec(mv["delta"])
                    balances[mv["entity_id"]] = balances.get(mv["entity_id"], ZERO) + delta
                for entity_id, amount in balances.items():
                    if amount == 0:
                        continue
                    currency = order["settlement_currency"]
                    if amount < 0:
                        # 负待结算（如商家责任空跑赔付）结转为穿仓欠款
                        self._move_amount(conn, entity_id, currency, "PENDING",
                                          -amount, order["order_id"], None, release_id,
                                          "RELEASE_OUT", business_time, recorded_at, "negative pending cleared")
                        self._move_amount(conn, entity_id, currency, "DEBT",
                                          -amount, order["order_id"], None, release_id,
                                          "DEBT_FROM_RELEASE", business_time, recorded_at, "negative pending to debt")
                    else:
                        self._move_amount(conn, entity_id, currency, "PENDING",
                                          -amount, order["order_id"], None, release_id,
                                          "RELEASE_OUT", business_time, recorded_at, "release pending out")
                        self._move_amount(conn, entity_id, currency, "SETTLED",
                                          amount, order["order_id"], None, release_id,
                                          "RELEASE_IN", business_time, recorded_at, "release settled in")
                        self.repay_debt(conn, entity_id, currency, recorded_at)
                conn.execute(
                    "UPDATE orders SET funds_stage='RELEASED', release_id=? WHERE order_id=?",
                    (release_id, order["order_id"]),
                )
                released += 1

            conn.execute(
                "INSERT INTO settlement_releases(release_id, country, release_until, recorded_at, "
                "released_orders_count, created_at) VALUES(?,?,?,?,?,?)",
                (release_id, country, release_until, recorded_at, released, now_iso()),
            )
        return 200, {"ok": True, "release_id": release_id, "released_orders_count": released}

    # ------------------------------------------------------------------ 查询
    def get_account_balance(self, entity_id: str, query: dict[str, str]) -> tuple[int, dict]:
        from orgs import OrgService
        actor = _actor()
        org_service = OrgService(self.db)
        if not org_service.can_view_entity(actor, entity_id):
            raise ApiError(403, "FORBIDDEN")
        currency = str(query.get("currency") or "").strip().upper()
        if not currency:
            raise ApiError(400, "INVALID_ARGUMENT", "currency 必填")
        as_of = query.get("as_of")
        decimals = self._currency_decimals(currency)
        with self.db.transaction(immediate=False) as conn:
            values = self._balance_values(conn, entity_id, currency, as_of)
        values_fmt = {k: fmt(v, decimals) for k, v in values.items()}
        available = values["settled_balance"] - values["frozen_balance"] - values["pending_withdrawal"] - values["debt_balance"]
        if available < 0:
            available = ZERO
        return 200, {
            "ok": True,
            "entity_id": entity_id,
            "currency": currency,
            "as_of": as_of,
            "pending_balance": values_fmt["pending_balance"],
            "settled_balance": values_fmt["settled_balance"],
            "frozen_balance": values_fmt["frozen_balance"],
            "debt_balance": values_fmt["debt_balance"],
            "withdrawn_total": values_fmt["withdrawn_total"],
            "pending_withdrawal": values_fmt["pending_withdrawal"],
            "available_balance": fmt(available, decimals),
        }

    def _currency_decimals(self, currency: str) -> int:
        with self.db.transaction(immediate=False) as conn:
            row = conn.execute(
                "SELECT currency_decimals FROM rules WHERE settlement_currency=? "
                "ORDER BY effective_from DESC, published_at DESC LIMIT 1", (currency,)
            ).fetchone()
        return int(row["currency_decimals"]) if row else 2

    def _balance_values(self, conn, entity_id: str, currency: str, as_of: str | None) -> dict:
        cols = ("pending_balance", "settled_balance", "frozen_balance", "debt_balance",
                "withdrawn_total", "pending_withdrawal")
        if as_of:
            cutoff = try_parse_time(as_of)
            values = {c: ZERO for c in cols}
            map_col = {"PENDING": "pending_balance", "SETTLED": "settled_balance",
                       "FROZEN": "frozen_balance", "DEBT": "debt_balance",
                       "WITHDRAWN": "withdrawn_total", "PENDING_WITHDRAWAL": "pending_withdrawal"}
            rows = conn.execute(
                "SELECT bucket, delta, recorded_at FROM account_movements WHERE entity_id=? AND currency=?",
                (entity_id, currency),
            ).fetchall()
            for mv in rows:
                ts = try_parse_time(mv["recorded_at"])
                if cutoff is not None and ts is not None and ts > cutoff:
                    continue
                col = map_col.get(mv["bucket"])
                if col:
                    values[col] += dec(mv["delta"])
            return values
        row = conn.execute(
            "SELECT * FROM accounts WHERE entity_id=? AND currency=?", (entity_id, currency)
        ).fetchone()
        if row is None:
            return {c: ZERO for c in cols}
        return {c: dec(row[c] or "0") for c in cols}


def _actor() -> str:
    from db import get_actor_id
    return get_actor_id()
