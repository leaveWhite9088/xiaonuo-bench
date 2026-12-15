# -*- coding: utf-8 -*-
"""Round 2（#13–#28）在线迁移：营销池与联合券、专属协议、售后退款、争议、增值费、穿仓追偿、阶梯清算、账户流水。

原则：只加表、只加列（自带默认值）、只回填新列；第 1 轮的老行一个都不改写。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from domain.parties import PLATFORM_ENTITY, TAX_ENTITY
from storage.schema import add_columns, create_index

_V2_STATEMENTS = (
    # 账户流水：资金池变动的唯一写入口，也是 as_of 历史余额的回放依据
    """CREATE TABLE IF NOT EXISTS pool_movements (
        seq                INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id          TEXT NOT NULL,
        currency           TEXT NOT NULL,
        pending            TEXT NOT NULL DEFAULT '0',
        settled            TEXT NOT NULL DEFAULT '0',
        frozen             TEXT NOT NULL DEFAULT '0',
        debt               TEXT NOT NULL DEFAULT '0',
        withdrawn_total    TEXT NOT NULL DEFAULT '0',
        pending_withdrawal TEXT NOT NULL DEFAULT '0',
        ref_type           TEXT NOT NULL,
        ref_id             TEXT NOT NULL,
        recorded_at        TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_pool_movements_entity ON pool_movements(entity_id, currency, recorded_at, seq)",

    # 联合营销活动池：budget_used / orders_count 是物化计数，可由 order_coupons 重算
    """CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id        TEXT PRIMARY KEY,
        country            TEXT NOT NULL,
        currency           TEXT NOT NULL,
        budget_cap         TEXT NOT NULL,
        budget_used        TEXT NOT NULL DEFAULT '0',
        orders_count       INTEGER NOT NULL DEFAULT 0,
        platform_ratio     TEXT NOT NULL,
        agent_ratio        TEXT NOT NULL,
        merchant_ratio     TEXT NOT NULL,
        min_order_amount   TEXT NOT NULL DEFAULT '0',
        allowed_categories TEXT,
        effective_from     TEXT NOT NULL,
        effective_to       TEXT,
        recorded_at        TEXT NOT NULL,
        content_hash       TEXT NOT NULL)""",

    """CREATE TABLE IF NOT EXISTS coupons (
        coupon_id          TEXT PRIMARY KEY,
        campaign_id        TEXT,
        discount_amount    TEXT NOT NULL,
        user_id            TEXT,
        expires_at         TEXT,
        platform_ratio     TEXT,
        agent_ratio        TEXT,
        merchant_ratio     TEXT,
        allowed_categories TEXT,
        status             TEXT NOT NULL,
        bound_at           TEXT NOT NULL,
        used_order_id      TEXT,
        used_at            TEXT,
        content_hash       TEXT NOT NULL)""",

    # 券核销流水：ACTIVE 的那一条就是当前占用预算的那一条（退券后置为 RESTORED）
    """CREATE TABLE IF NOT EXISTS order_coupons (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id       TEXT NOT NULL,
        coupon_id      TEXT NOT NULL,
        campaign_id    TEXT,
        discount       TEXT NOT NULL,
        merchant_share TEXT NOT NULL,
        platform_share TEXT NOT NULL,
        agent_share    TEXT NOT NULL,
        status         TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        restored_at    TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_order_coupons_campaign ON order_coupons(campaign_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_order_coupons_order ON order_coupons(order_id)",

    # 商家 / 门店专属协议：不可变版本（contract_id + recorded_at 唯一）
    """CREATE TABLE IF NOT EXISTS contracts (
        seq                   INTEGER PRIMARY KEY AUTOINCREMENT,
        contract_id           TEXT NOT NULL,
        target_id             TEXT NOT NULL,
        target_type           TEXT NOT NULL,
        commission_tiers      TEXT NOT NULL,
        settlement_delay_days INTEGER NOT NULL,
        effective_from        TEXT NOT NULL,
        effective_to          TEXT,
        recorded_at           TEXT NOT NULL,
        content_hash          TEXT NOT NULL,
        UNIQUE(contract_id, recorded_at))""",
    "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id, recorded_at, effective_from)",

    # 售后退款：status = APPLIED / PENDING_ORDER（早于完单到达，暂存）/ REJECTED
    """CREATE TABLE IF NOT EXISTS refunds (
        seq                      INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id                 TEXT NOT NULL,
        event_id                 TEXT NOT NULL,
        refund_id                TEXT NOT NULL,
        reason                   TEXT NOT NULL,
        status                   TEXT NOT NULL,
        line_refunds             TEXT NOT NULL,
        refund_items_amount      TEXT,
        refund_delivery_amount   TEXT NOT NULL,
        refund_tax_amount        TEXT,
        total_refund_to_customer TEXT NOT NULL,
        fx_rate                  TEXT NOT NULL,
        refunded_at              TEXT NOT NULL,
        recorded_at              TEXT NOT NULL,
        entry_id                 TEXT,
        detail                   TEXT,
        content_hash             TEXT NOT NULL,
        UNIQUE(order_id, refund_id))""",
    "CREATE INDEX IF NOT EXISTS idx_refunds_order_status ON refunds(order_id, status, seq)",

    # 订单退款累计状态（首次退款时开行）
    """CREATE TABLE IF NOT EXISTS order_refund_state (
        order_id TEXT PRIMARY KEY,
        state    TEXT NOT NULL)""",

    """CREATE TABLE IF NOT EXISTS disputes (
        dispute_id             TEXT PRIMARY KEY,
        order_id               TEXT NOT NULL,
        merchant_id            TEXT NOT NULL,
        agent_id               TEXT,
        store_id               TEXT,
        currency               TEXT NOT NULL,
        freeze_amount          TEXT NOT NULL,
        reason                 TEXT,
        status                 TEXT NOT NULL,
        verdict                TEXT,
        penalty_total          TEXT NOT NULL DEFAULT '0',
        merchant_penalty_ratio TEXT,
        opened_at              TEXT NOT NULL,
        recorded_at            TEXT NOT NULL,
        resolve_event_id       TEXT,
        resolved_at            TEXT,
        entry_id               TEXT,
        content_hash           TEXT NOT NULL)""",

    """CREATE TABLE IF NOT EXISTS value_added_charges (
        charge_id     TEXT PRIMARY KEY,
        merchant_id   TEXT NOT NULL,
        country       TEXT NOT NULL,
        currency      TEXT NOT NULL,
        service_type  TEXT NOT NULL,
        amount_ex_tax TEXT NOT NULL,
        tax_rate      TEXT NOT NULL,
        tax_amount    TEXT NOT NULL,
        debt_incurred TEXT NOT NULL DEFAULT '0',
        occurred_at   TEXT NOT NULL,
        recorded_at   TEXT NOT NULL,
        entry_id      TEXT NOT NULL,
        content_hash  TEXT NOT NULL)""",

    """CREATE TABLE IF NOT EXISTS clawbacks (
        clawback_id      TEXT PRIMARY KEY,
        merchant_id      TEXT NOT NULL,
        currency         TEXT NOT NULL,
        recorded_at      TEXT NOT NULL,
        recovered_amount TEXT NOT NULL,
        remaining_debt   TEXT NOT NULL,
        content_hash     TEXT NOT NULL)""",

    """CREATE TABLE IF NOT EXISTS delivery_adjustments (
        adjustment_id      TEXT PRIMARY KEY,
        order_id           TEXT NOT NULL,
        extra_rider_payout TEXT NOT NULL,
        platform_share     TEXT NOT NULL,
        agent_share        TEXT NOT NULL,
        reason             TEXT,
        occurred_at        TEXT NOT NULL,
        recorded_at        TEXT NOT NULL,
        entry_id           TEXT NOT NULL,
        content_hash       TEXT NOT NULL)""",

    # 月度阶梯清算批次（settlement_id 幂等；response 留存供重放）
    """CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id TEXT PRIMARY KEY,
        country       TEXT NOT NULL,
        period        TEXT NOT NULL,
        settled_at    TEXT NOT NULL,
        recorded_at   TEXT NOT NULL,
        response      TEXT NOT NULL,
        content_hash  TEXT NOT NULL)""",
)


def migrate_round2(conn: sqlite3.Connection) -> None:
    for statement in _V2_STATEMENTS:
        conn.execute(statement)

    add_columns(conn, "ledger_entries", {
        "store_id": "TEXT",          # 门店归属（组织视角账本按门店/商家/代理汇总）
        "ref_type": "TEXT",          # 引发分录的业务对象类型
        "ref_id": "TEXT",            # 及其编号
    })
    add_columns(conn, "settlements", {
        "platform_commission": "TEXT NOT NULL DEFAULT '0'",
        "agent_commission": "TEXT NOT NULL DEFAULT '0'",
    })
    add_columns(conn, "orders", {
        "contract_seq": "INTEGER",   # 下单时命中的专属协议版本（NULL = 国家通用规则）
        "coupon_plan": "TEXT",       # 下单时已解析并锁定的联合券分摊结果（JSON）
    })
    create_index(conn, "idx_ledger_store", "ledger_entries", "store_id, seq")
    create_index(conn, "idx_ledger_merchant_period", "ledger_entries", "merchant_id, period, seq")

    # ---- 回填：只读老数据、只补新列 ----
    conn.execute(
        "UPDATE ledger_entries SET store_id = (SELECT o.store_id FROM orders o WHERE o.order_id = ledger_entries.order_id)"
        " WHERE store_id IS NULL"
    )
    for row in conn.execute("SELECT order_id, detail FROM settlements").fetchall():
        detail = json.loads(row["detail"])
        conn.execute(
            "UPDATE settlements SET platform_commission=?, agent_commission=? WHERE order_id=?",
            (str(Decimal(str(detail.get("platform_commission", "0")))),
             str(Decimal(str(detail.get("agent_commission", "0")))), row["order_id"]),
        )
    seed_pool_movements(conn)


def seed_pool_movements(conn: sqlite3.Connection) -> None:
    """用第 1 轮的总账分录与释放记录给账户流水播种，使升级前的 as_of 历史余额同样可回放。

    每条分录入账时各方金额进 pending（recorded_at = 分录知晓时间）；已释放的分录再补一条
    pending → settled 的搬移（released_at）。与第 1 轮“按账本回放 as_of”的口径完全一致。
    """
    parties = (("merchant_id", "merchant_delta"), ("agent_id", "agent_delta"), ("rider_id", "rider_delta"),
               (None, "platform_delta"), (None, "tax_delta"))
    insert = (
        "INSERT INTO pool_movements(entity_id, currency, pending, settled, ref_type, ref_id, recorded_at)"
        " VALUES (?,?,?,?,?,?,?)"
    )
    rows = conn.execute(
        "SELECT entry_id, merchant_id, agent_id, rider_id, currency, merchant_delta, platform_delta, agent_delta,"
        " rider_delta, tax_delta, funds_stage, release_id, recorded_at, released_at"
        " FROM ledger_entries ORDER BY recorded_at, seq"
    ).fetchall()
    for row in rows:
        released = row["funds_stage"] == "RELEASED"
        for column, delta_column in parties:
            entity_id = row[column] if column else (PLATFORM_ENTITY if delta_column == "platform_delta" else TAX_ENTITY)
            delta = Decimal(row[delta_column])
            if not entity_id or delta == 0:
                continue
            text = str(delta)
            conn.execute(insert, (entity_id, row["currency"], text, "0", "ENTRY", row["entry_id"], row["recorded_at"]))
            if released:
                conn.execute(insert, (entity_id, row["currency"], str(-delta), text, "RELEASE",
                                      row["release_id"] or "", row["released_at"]))
