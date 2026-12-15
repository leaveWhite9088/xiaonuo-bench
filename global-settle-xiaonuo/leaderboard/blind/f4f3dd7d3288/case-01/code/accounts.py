# -*- coding: utf-8 -*-
"""账户多资金池：append-only 变动流水驱动，余额 = 分池求和，as_of 可重放。

资金池语义：
- PENDING   担保待结算池（完单/取消结清先进入，不可提现）
- SETTLED   已入账结算池（释放后计入可用；冻结只挂 earmark 不减本池）
- FROZEN    争议冻结挂账（可超额挂冻，availabe = max(0, settled - frozen - 提现中)）
- DEBT      穿仓欠款池（售后退款/争议罚没/增值扣费把已释放结余扣穿时转入）
- WITHDRAWN / PENDING_WITHDRAWAL  提现相关（Round 3 启用）

欠款规则：
- 负向调整（退款/罚没/扣费）打到已释放资金时，settled 扣穿部分自动转 DEBT；
- 正向入账（释放/提前结转）优先冲抵 DEBT，填平后才恢复可用。
"""
from __future__ import annotations

import sqlite3
from decimal import Decimal

from money import fmt_money, parse_decimal
from orgs import PLATFORM_ENTITY
from timeutil import parse_ts

BUCKETS = ("PENDING", "SETTLED", "FROZEN", "DEBT", "WITHDRAWN", "PENDING_WITHDRAWAL")


class DebtError(Exception):
    pass


def add_movement(conn: sqlite3.Connection, entity_id: str, currency: str, bucket: str,
                 delta: Decimal, ref_kind: str, ref_id: str | None, recorded_at: str) -> None:
    if delta == 0 or not entity_id:
        return
    conn.execute(
        """INSERT INTO account_movements (entity_id, currency, bucket, delta, ref_kind, ref_id, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (entity_id, currency, bucket, str(delta), ref_kind, ref_id, recorded_at),
    )


def bucket_sum(conn: sqlite3.Connection, entity_id: str, currency: str, bucket: str,
               as_of: str | None = None) -> Decimal:
    total = Decimal("0")
    as_of_dt = parse_ts(as_of) if as_of else None
    for row in conn.execute(
        "SELECT delta, recorded_at FROM account_movements WHERE entity_id = ? AND currency = ? AND bucket = ?",
        (entity_id, currency, bucket),
    ).fetchall():
        if as_of_dt is not None and parse_ts(row["recorded_at"]) > as_of_dt:
            continue
        total += parse_decimal(row["delta"])
    return total


def all_bucket_sums(conn: sqlite3.Connection, entity_id: str, currency: str,
                    as_of: str | None = None) -> dict[str, Decimal]:
    sums = {b: Decimal("0") for b in BUCKETS}
    as_of_dt = parse_ts(as_of) if as_of else None
    for row in conn.execute(
        "SELECT bucket, delta, recorded_at FROM account_movements WHERE entity_id = ? AND currency = ?",
        (entity_id, currency),
    ).fetchall():
        if as_of_dt is not None and parse_ts(row["recorded_at"]) > as_of_dt:
            continue
        sums[row["bucket"]] = sums.get(row["bucket"], Decimal("0")) + parse_decimal(row["delta"])
    return sums


def party_entities(entry: sqlite3.Row) -> list[tuple[str, Decimal]]:
    """账本行 → (实体, 金额) 列表（税不属于任何资金账户）。"""
    out: list[tuple[str, Decimal]] = []
    for key, col in (("merchant_id", "merchant_delta"), ("agent_id", "agent_delta"),
                     ("rider_id", "rider_delta")):
        if entry[key]:
            out.append((entry[key], parse_decimal(entry[col])))
    out.append((PLATFORM_ENTITY, parse_decimal(entry["platform_delta"])))
    return out


def post_entry_to_pending(conn: sqlite3.Connection, entry: sqlite3.Row, recorded_at: str) -> None:
    """结算类分录：各相关方进 PENDING 担保池。"""
    for entity, amount in party_entities(entry):
        add_movement(conn, entity, entry["currency"], "PENDING", amount,
                     entry["entry_type"], entry["entry_id"], recorded_at)


def settle_positive_offset_debt(conn: sqlite3.Connection, entity: str, currency: str,
                                amount: Decimal, ref_kind: str, ref_id: str,
                                recorded_at: str) -> None:
    """资金从 PENDING 结转 SETTLED；若有欠款，正入账优先冲抵 DEBT。"""
    add_movement(conn, entity, currency, "PENDING", -amount, ref_kind, ref_id, recorded_at)
    remaining = amount
    if remaining > 0:
        debt = bucket_sum(conn, entity, currency, "DEBT")
        offset = min(remaining, debt) if debt > 0 else Decimal("0")
        if offset > 0:
            add_movement(conn, entity, currency, "DEBT", -offset, ref_kind, ref_id, recorded_at)
            remaining -= offset
    add_movement(conn, entity, currency, "SETTLED", remaining, ref_kind, ref_id, recorded_at)


def settle_entry(conn: sqlite3.Connection, entry: sqlite3.Row, recorded_at: str,
                 ref_kind: str = "RELEASE", ref_id: str | None = None) -> None:
    """把一条账本行的各方资金从 PENDING 结转 SETTLED（带欠款冲抵）。"""
    for entity, amount in party_entities(entry):
        if amount == 0:
            continue
        if amount > 0:
            settle_positive_offset_debt(conn, entity, entry["currency"], amount,
                                        ref_kind, ref_id or entry["entry_id"], recorded_at)
        else:
            add_movement(conn, entity, entry["currency"], "PENDING", -amount,
                         ref_kind, ref_id or entry["entry_id"], recorded_at)
            add_movement(conn, entity, entry["currency"], "SETTLED", amount,
                         ref_kind, ref_id or entry["entry_id"], recorded_at)


def apply_settled_delta(conn: sqlite3.Connection, entity: str, currency: str, delta: Decimal,
                        ref_kind: str, ref_id: str, recorded_at: str,
                        debt_allowed: bool = False) -> Decimal:
    """对已释放资金施加正负调整。

    负向调整把 settled 扣穿且 debt_allowed 时，穿仓部分转 DEBT；
    正向调整优先冲抵既有 DEBT。返回本次新增欠款（非负）。
    """
    if delta == 0:
        return Decimal("0")
    incurred = Decimal("0")
    if delta > 0:
        debt = bucket_sum(conn, entity, currency, "DEBT")
        offset = min(delta, debt) if debt > 0 else Decimal("0")
        if offset > 0:
            add_movement(conn, entity, currency, "DEBT", -offset, ref_kind, ref_id, recorded_at)
        add_movement(conn, entity, currency, "SETTLED", delta - offset, ref_kind, ref_id, recorded_at)
        return Decimal("0")

    add_movement(conn, entity, currency, "SETTLED", delta, ref_kind, ref_id, recorded_at)
    if debt_allowed:
        settled = bucket_sum(conn, entity, currency, "SETTLED")
        if settled < 0:
            incurred = -settled
            add_movement(conn, entity, currency, "SETTLED", incurred, ref_kind, ref_id, recorded_at)
            add_movement(conn, entity, currency, "DEBT", incurred, ref_kind, ref_id, recorded_at)
    return incurred


def freeze(conn: sqlite3.Connection, entity: str, currency: str, amount: Decimal,
           ref_kind: str, ref_id: str, recorded_at: str) -> None:
    add_movement(conn, entity, currency, "FROZEN", amount, ref_kind, ref_id, recorded_at)


def unfreeze(conn: sqlite3.Connection, entity: str, currency: str, amount: Decimal,
             ref_kind: str, ref_id: str, recorded_at: str) -> None:
    add_movement(conn, entity, currency, "FROZEN", -amount, ref_kind, ref_id, recorded_at)


# ---------------------------------------------------------------- 余额查询

def get_account_balance(conn: sqlite3.Connection, actor_can_view: bool, entity_id: str,
                        query: dict) -> tuple[int, dict]:
    currency = query.get("currency")
    if not currency:
        return 400, {"ok": False, "error": "MISSING_FIELD", "detail": "currency 必填"}
    if not actor_can_view:
        return 403, {"ok": False, "error": "FORBIDDEN"}
    as_of = query.get("as_of") or None
    sums = all_bucket_sums(conn, entity_id, currency, as_of)
    decimals = currency_decimals(conn, currency)
    settled = sums["SETTLED"]
    available = settled - sums["FROZEN"] - sums["PENDING_WITHDRAWAL"]
    if available < 0:
        available = Decimal("0")
    return 200, {
        "ok": True,
        "entity_id": entity_id,
        "currency": currency,
        "as_of": as_of,
        "pending_balance": fmt_money(sums["PENDING"], decimals),
        "settled_balance": fmt_money(settled, decimals),
        "frozen_balance": fmt_money(sums["FROZEN"], decimals),
        "debt_balance": fmt_money(sums["DEBT"], decimals),
        "withdrawn_total": fmt_money(sums["WITHDRAWN"], decimals),
        "pending_withdrawal": fmt_money(sums["PENDING_WITHDRAWAL"], decimals),
        "available_balance": fmt_money(available, decimals),
    }


def currency_decimals(conn: sqlite3.Connection, currency: str) -> int:
    row = conn.execute(
        "SELECT currency_decimals FROM rules WHERE settlement_currency = ? "
        "ORDER BY published_at DESC LIMIT 1",
        (currency,),
    ).fetchone()
    return int(row["currency_decimals"]) if row else 2


# ---------------------------------------------------------------- #24 主动追偿

def clawback(conn: sqlite3.Connection, payload: dict) -> tuple[int, dict]:
    from db import check_stage_fault
    from ledger import entry_due
    from orgs import current_org

    clawback_id = payload.get("clawback_id")
    merchant_id = payload.get("merchant_id")
    currency = payload.get("currency")
    recorded_at = payload.get("recorded_at")
    if not clawback_id or not merchant_id or not currency or not recorded_at:
        return 400, {"ok": False, "error": "MISSING_FIELD",
                     "detail": "clawback_id/merchant_id/currency/recorded_at 必填"}
    existing = conn.execute(
        "SELECT recovered_amount, remaining_debt FROM clawbacks WHERE clawback_id = ?",
        (clawback_id,),
    ).fetchone()
    if existing is not None:
        return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                     "recovered_amount": existing["recovered_amount"],
                     "remaining_debt": existing["remaining_debt"], "duplicate": True}
    if current_org(conn, merchant_id) is None:
        return 404, {"ok": False, "error": "NOT_FOUND", "merchant_id": merchant_id}

    decimals = currency_decimals(conn, currency)
    now_dt = parse_ts(recorded_at)

    # 1) 该商家名下已满担保期的待结算款提前结转
    due_entries = conn.execute(
        """SELECT e.* FROM ledger_entries e JOIN orders o ON o.order_id = e.order_id
           WHERE e.released = 0 AND e.currency = ? AND e.merchant_id = ?
             AND e.entry_type IN ('SETTLEMENT', 'CANCELLATION', 'REFUND', 'DELIVERY_ADJUSTMENT')""",
        (currency, merchant_id),
    ).fetchall()
    for entry in due_entries:
        if entry_due(conn, entry, now_dt):
            conn.execute(
                "UPDATE ledger_entries SET released = 1, release_id = ?, release_recorded_at = ? "
                "WHERE entry_id = ?",
                (f"CLAWBACK:{clawback_id}", recorded_at, entry["entry_id"]),
            )
            settle_entry(conn, entry, recorded_at, ref_kind="CLAWBACK_SETTLE",
                         ref_id=clawback_id)
    check_stage_fault("FAIL_MID_CLAWBACK")

    # 2) 可用已结算资金冲抵欠款
    debt = bucket_sum(conn, merchant_id, currency, "DEBT")
    settled = bucket_sum(conn, merchant_id, currency, "SETTLED")
    recovered = min(max(settled, Decimal("0")), max(debt, Decimal("0")))
    if recovered > 0:
        add_movement(conn, merchant_id, currency, "SETTLED", -recovered,
                     "CLAWBACK", clawback_id, recorded_at)
        add_movement(conn, merchant_id, currency, "DEBT", -recovered,
                     "CLAWBACK", clawback_id, recorded_at)
    remaining = debt - recovered
    if remaining < 0:
        remaining = Decimal("0")

    conn.execute(
        """INSERT INTO clawbacks (clawback_id, merchant_id, currency, recovered_amount, remaining_debt, recorded_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (clawback_id, merchant_id, currency,
         fmt_money(recovered, decimals), fmt_money(remaining, decimals), recorded_at),
    )
    return 200, {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                 "recovered_amount": fmt_money(recovered, decimals),
                 "remaining_debt": fmt_money(remaining, decimals)}
