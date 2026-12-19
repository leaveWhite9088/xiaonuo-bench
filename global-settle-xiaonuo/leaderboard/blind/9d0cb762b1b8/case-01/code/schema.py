# -*- coding: utf-8 -*-
"""SQLite 表结构定义与**在线非破坏性平滑迁移**。

三轮演进红线：任何轮次启动时都只能 `CREATE TABLE IF NOT EXISTS` 与
`ALTER TABLE ... ADD COLUMN`（先查 `PRAGMA table_info` 幂等判断），
**绝不 DROP 任何承载历史订单/在途款/总账数据的表**。
"""
from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 3

# 每张表的“追加列”清单：老库升级时若缺列则 ALTER 补齐。
_COLUMN_PATCHES: dict[str, list[tuple[str, str]]] = {
    "org_nodes": [],
    "orders": [
        # Round 2 增量列（老库升级时动态补齐，绝不删表）
        ("commission_tiers_json", "commission_tiers_json TEXT"),
        ("delay_days", "delay_days INTEGER NOT NULL DEFAULT 0"),
        ("coupon_discount_minor", "coupon_discount_minor INTEGER NOT NULL DEFAULT 0"),
        ("coupon_merchant_minor", "coupon_merchant_minor INTEGER NOT NULL DEFAULT 0"),
        ("coupon_subsidy_minor", "coupon_subsidy_minor INTEGER NOT NULL DEFAULT 0"),
        ("gmv_refunded_minor", "gmv_refunded_minor INTEGER NOT NULL DEFAULT 0"),
        ("commission_base_minor", "commission_base_minor INTEGER NOT NULL DEFAULT 0"),
        # Round 3 增量列：跨境汇率锁定与并购过户后的责任承接
        ("fx_rate_used", "fx_rate_used TEXT"),
        ("liability_merchant_id", "liability_merchant_id TEXT"),
        ("liability_agent_id", "liability_agent_id TEXT"),
    ],
    "accounts": [],
    "settlement_items": [],
    "ledger_entries": [
        ("country", "country TEXT"),
        ("natural_period", "natural_period TEXT"),
    ],
}

_DDL: tuple[str, ...] = (
    # ---- 组织架构（双时间线：effective_from=生效时间 / recorded_at=系统知晓时间）
    """
    CREATE TABLE IF NOT EXISTS org_nodes (
        node_id        TEXT NOT NULL,
        node_type      TEXT NOT NULL,
        parent_id      TEXT,
        country        TEXT,
        metadata_json  TEXT,
        change_id      TEXT,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        PRIMARY KEY (node_id, effective_from)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_org_parent ON org_nodes(parent_id)",
    # ---- 门店营业状态事件流
    """
    CREATE TABLE IF NOT EXISTS store_status_events (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        store_id       TEXT NOT NULL,
        event_id       TEXT,
        status         TEXT NOT NULL,
        reason         TEXT,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_store_status ON store_status_events(store_id, effective_from)",
    # ---- 骑手档案
    """
    CREATE TABLE IF NOT EXISTS riders (
        rider_id       TEXT NOT NULL,
        agent_id       TEXT NOT NULL,
        country        TEXT,
        tier           TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        PRIMARY KEY (rider_id, effective_from)
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_riders_agent ON riders(agent_id)",
    # ---- 国家清结算规则（整包 JSON 落盘 + 关键列冗余，便于索引与查询）
    """
    CREATE TABLE IF NOT EXISTS rules (
        rule_id             TEXT PRIMARY KEY,
        country             TEXT NOT NULL,
        settlement_currency TEXT NOT NULL,
        currency_decimals   INTEGER NOT NULL,
        tax_mode            TEXT NOT NULL,
        settlement_delay_days INTEGER NOT NULL DEFAULT 0,
        effective_from      TEXT NOT NULL,
        effective_to        TEXT,
        published_at        TEXT NOT NULL,
        payload_json        TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_rules_country ON rules(country, effective_from)",
    # ---- 订单主表（含终局分账快照，便于 explain 直接回放）
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id             TEXT PRIMARY KEY,
        country              TEXT NOT NULL,
        store_id             TEXT NOT NULL,
        rider_id             TEXT,
        order_currency       TEXT NOT NULL,
        channel              TEXT,
        status               TEXT NOT NULL,
        create_event_id      TEXT,
        payload_json         TEXT NOT NULL,
        delivery_json        TEXT NOT NULL,
        lines_json           TEXT NOT NULL,
        rule_id              TEXT,
        settlement_currency  TEXT,
        currency_decimals    INTEGER NOT NULL DEFAULT 2,
        tax_mode             TEXT,
        merchant_id          TEXT,
        agent_id             TEXT,
        rider_tier           TEXT,
        gmv_net_minor        INTEGER NOT NULL DEFAULT 0,
        net_goods_minor      INTEGER NOT NULL DEFAULT 0,
        tax_minor            INTEGER NOT NULL DEFAULT 0,
        goods_gross_minor    INTEGER NOT NULL DEFAULT 0,
        tax_breakdown_json   TEXT,
        splits_json          TEXT,
        rider_earnings_minor INTEGER NOT NULL DEFAULT 0,
        customer_paid_minor  INTEGER NOT NULL DEFAULT 0,
        ordered_at           TEXT,
        completed_at         TEXT,
        cancelled_at         TEXT,
        recorded_at          TEXT,
        settlement_at        TEXT,
        funds_stage          TEXT NOT NULL DEFAULT 'CREATED',
        cancel_stage         TEXT,
        cancel_fault         TEXT,
        period               TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_orders_merchant ON orders(merchant_id, period, status)",
    "CREATE INDEX IF NOT EXISTS ix_orders_store ON orders(store_id)",
    # ---- 订单商品行明细（含逐行净额/税额，供审计重放）
    """
    CREATE TABLE IF NOT EXISTS order_lines (
        order_id     TEXT NOT NULL,
        line_no      INTEGER NOT NULL,
        line_id      TEXT,
        sku          TEXT,
        category     TEXT,
        unit_price   TEXT,
        qty          INTEGER NOT NULL DEFAULT 1,
        tax_rate     TEXT,
        gross_minor  INTEGER NOT NULL DEFAULT 0,
        net_minor    INTEGER NOT NULL DEFAULT 0,
        tax_minor    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (order_id, line_no)
    )
    """,
    # ---- 五方总账分录
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        seq                INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id           TEXT NOT NULL,
        entry_type         TEXT NOT NULL,
        period             TEXT,
        currency           TEXT,
        merchant_id        TEXT,
        agent_id           TEXT,
        rider_id           TEXT,
        merchant_delta     INTEGER NOT NULL DEFAULT 0,
        platform_delta     INTEGER NOT NULL DEFAULT 0,
        agent_delta        INTEGER NOT NULL DEFAULT 0,
        rider_delta        INTEGER NOT NULL DEFAULT 0,
        tax_delta          INTEGER NOT NULL DEFAULT 0,
        customer_cash_delta INTEGER NOT NULL DEFAULT 0,
        occurred_at        TEXT,
        recorded_at        TEXT,
        explanation        TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_ledger_order ON ledger_entries(order_id)",
    # ---- 多资金池账户（整数最小单位聚合，热路径直接读）
    """
    CREATE TABLE IF NOT EXISTS accounts (
        entity_id               TEXT NOT NULL,
        entity_type             TEXT,
        currency                TEXT NOT NULL,
        decimals                INTEGER NOT NULL DEFAULT 2,
        pending_minor           INTEGER NOT NULL DEFAULT 0,
        settled_minor           INTEGER NOT NULL DEFAULT 0,
        frozen_minor            INTEGER NOT NULL DEFAULT 0,
        debt_minor              INTEGER NOT NULL DEFAULT 0,
        withdrawn_minor         INTEGER NOT NULL DEFAULT 0,
        pending_withdrawal_minor INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (entity_id, currency)
    )
    """,
    # ---- 账户流水（支撑 as_of 历史余额回溯）
    """
    CREATE TABLE IF NOT EXISTS account_postings (
        seq         INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id   TEXT NOT NULL,
        currency    TEXT NOT NULL,
        pool        TEXT NOT NULL,
        delta_minor INTEGER NOT NULL,
        order_id    TEXT,
        entry_type  TEXT,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_postings_entity ON account_postings(entity_id, currency, pool)",
    # ---- T+N 担保待结算队列
    """
    CREATE TABLE IF NOT EXISTS settlement_items (
        seq         INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id    TEXT NOT NULL,
        entity_id   TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        country     TEXT NOT NULL,
        currency    TEXT NOT NULL,
        decimals    INTEGER NOT NULL DEFAULT 2,
        amount_minor INTEGER NOT NULL,
        due_at      TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        released    INTEGER NOT NULL DEFAULT 0,
        release_id  TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_settle_due ON settlement_items(released, country, due_at)",
    # ---- 乱序事件暂存（complete/cancel 先于 create 到达）
    """
    CREATE TABLE IF NOT EXISTS pending_events (
        order_id    TEXT NOT NULL,
        event_type  TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        event_id    TEXT,
        received_at TEXT NOT NULL,
        PRIMARY KEY (order_id, event_type)
    )
    """,
    # ---- 幂等事件台账
    """
    CREATE TABLE IF NOT EXISTS processed_events (
        event_key    TEXT PRIMARY KEY,
        order_id     TEXT,
        event_type   TEXT,
        processed_at TEXT
    )
    """,
    # ---- 内部元数据（schema 版本等）
    """
    CREATE TABLE IF NOT EXISTS meta_kv (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    # ================= Round 2 增量表（全部 IF NOT EXISTS，老库无损升级） =================
    """
    CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id        TEXT PRIMARY KEY,
        country            TEXT NOT NULL,
        currency           TEXT NOT NULL,
        decimals           INTEGER NOT NULL DEFAULT 2,
        budget_cap_minor   INTEGER NOT NULL DEFAULT 0,
        budget_used_minor  INTEGER NOT NULL DEFAULT 0,
        platform_ratio     TEXT NOT NULL DEFAULT '0',
        agent_ratio        TEXT NOT NULL DEFAULT '0',
        merchant_ratio     TEXT NOT NULL DEFAULT '1',
        min_order_minor    INTEGER NOT NULL DEFAULT 0,
        allowed_categories TEXT,
        effective_from     TEXT,
        effective_to       TEXT,
        recorded_at        TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS coupons (
        coupon_id      TEXT PRIMARY KEY,
        campaign_id    TEXT,
        discount_minor INTEGER NOT NULL DEFAULT 0,
        decimals       INTEGER NOT NULL DEFAULT 2,
        user_id        TEXT,
        expires_at     TEXT,
        status         TEXT NOT NULL DEFAULT 'ISSUED',
        used_order_id  TEXT,
        recorded_at    TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_coupons_campaign ON coupons(campaign_id, status)",
    """
    CREATE TABLE IF NOT EXISTS order_coupons (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id       TEXT NOT NULL,
        coupon_id      TEXT,
        campaign_id    TEXT,
        discount_minor INTEGER NOT NULL DEFAULT 0,
        platform_minor INTEGER NOT NULL DEFAULT 0,
        agent_minor    INTEGER NOT NULL DEFAULT 0,
        merchant_minor INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contracts (
        contract_id          TEXT PRIMARY KEY,
        target_id            TEXT NOT NULL,
        target_type          TEXT NOT NULL,
        commission_tiers_json TEXT,
        settlement_delay_days INTEGER,
        ext_config_json      TEXT,
        effective_from       TEXT,
        effective_to         TEXT,
        recorded_at          TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_contracts_target ON contracts(target_id, target_type)",
    """
    CREATE TABLE IF NOT EXISTS refunds (
        seq                   INTEGER PRIMARY KEY AUTOINCREMENT,
        refund_id             TEXT NOT NULL,
        order_id              TEXT NOT NULL,
        reason                TEXT NOT NULL,
        currency              TEXT NOT NULL,
        decimals              INTEGER NOT NULL DEFAULT 2,
        total_refund_minor    INTEGER NOT NULL DEFAULT 0,
        goods_refund_minor    INTEGER NOT NULL DEFAULT 0,
        delivery_refund_minor INTEGER NOT NULL DEFAULT 0,
        net_refund_minor      INTEGER NOT NULL DEFAULT 0,
        tax_refund_minor      INTEGER NOT NULL DEFAULT 0,
        merchant_delta        INTEGER NOT NULL DEFAULT 0,
        platform_delta        INTEGER NOT NULL DEFAULT 0,
        agent_delta           INTEGER NOT NULL DEFAULT 0,
        rider_delta           INTEGER NOT NULL DEFAULT 0,
        tax_delta             INTEGER NOT NULL DEFAULT 0,
        status                TEXT NOT NULL DEFAULT 'APPLIED',
        refunded_at           TEXT,
        recorded_at           TEXT,
        UNIQUE(order_id, refund_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS refund_lines (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        refund_id    TEXT NOT NULL,
        order_id     TEXT NOT NULL,
        line_id      TEXT,
        amount_minor INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_refund_lines ON refund_lines(order_id, line_id)",
    """
    CREATE TABLE IF NOT EXISTS pending_refunds (
        order_id    TEXT NOT NULL,
        refund_id   TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        received_at TEXT,
        PRIMARY KEY (order_id, refund_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS delivery_adjustments (
        seq              INTEGER PRIMARY KEY AUTOINCREMENT,
        adjustment_id    TEXT NOT NULL UNIQUE,
        order_id         TEXT NOT NULL,
        currency         TEXT NOT NULL,
        decimals         INTEGER NOT NULL DEFAULT 2,
        extra_minor      INTEGER NOT NULL DEFAULT 0,
        platform_minor   INTEGER NOT NULL DEFAULT 0,
        agent_minor      INTEGER NOT NULL DEFAULT 0,
        reason           TEXT,
        occurred_at      TEXT,
        recorded_at      TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS disputes (
        dispute_id     TEXT PRIMARY KEY,
        order_id       TEXT,
        merchant_id    TEXT NOT NULL,
        currency       TEXT NOT NULL,
        decimals       INTEGER NOT NULL DEFAULT 2,
        freeze_minor   INTEGER NOT NULL DEFAULT 0,
        frozen_minor   INTEGER NOT NULL DEFAULT 0,
        penalty_minor  INTEGER NOT NULL DEFAULT 0,
        status         TEXT NOT NULL DEFAULT 'OPEN',
        verdict        TEXT,
        reason         TEXT,
        opened_at      TEXT,
        resolved_at    TEXT,
        recorded_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS value_added_charges (
        charge_id       TEXT PRIMARY KEY,
        merchant_id     TEXT NOT NULL,
        country         TEXT,
        currency        TEXT NOT NULL,
        decimals        INTEGER NOT NULL DEFAULT 2,
        service_type    TEXT,
        amount_ex_minor INTEGER NOT NULL DEFAULT 0,
        tax_minor       INTEGER NOT NULL DEFAULT 0,
        total_minor     INTEGER NOT NULL DEFAULT 0,
        debt_minor      INTEGER NOT NULL DEFAULT 0,
        period          TEXT,
        occurred_at     TEXT,
        recorded_at     TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS debt_ledger (
        seq             INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id       TEXT NOT NULL,
        currency        TEXT NOT NULL,
        delta_minor     INTEGER NOT NULL,
        reason          TEXT,
        ref_id          TEXT,
        recorded_at     TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id  TEXT NOT NULL,
        country        TEXT,
        period         TEXT NOT NULL,
        payload_json   TEXT,
        applied_at     TEXT,
        PRIMARY KEY (settlement_id, period)
    )
    """,
    # 佣金台账：支撑月度阶梯清算与退单回补的精确对账
    """
    CREATE TABLE IF NOT EXISTS commission_ledger (
        seq              INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id         TEXT,
        refund_id        TEXT,
        merchant_id      TEXT,
        agent_id         TEXT,
        period           TEXT,
        country          TEXT,
        currency         TEXT NOT NULL,
        decimals         INTEGER NOT NULL DEFAULT 2,
        basis_minor      INTEGER NOT NULL DEFAULT 0,
        platform_minor   INTEGER NOT NULL DEFAULT 0,
        agent_minor      INTEGER NOT NULL DEFAULT 0,
        entry_kind       TEXT,
        occurred_at      TEXT,
        recorded_at      TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_commission_period ON commission_ledger(merchant_id, period)",
    # ================= Round 3 增量表（全部 IF NOT EXISTS，老库无损升级） =================
    """
    CREATE TABLE IF NOT EXISTS fx_rates (
        base_currency  TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        effective_date TEXT NOT NULL,
        rate           TEXT NOT NULL,
        spread_bps     INTEGER NOT NULL DEFAULT 0,
        decimals       INTEGER NOT NULL DEFAULT 6,
        recorded_at    TEXT,
        PRIMARY KEY (base_currency, quote_currency, effective_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS store_transfers (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        transfer_id    TEXT NOT NULL UNIQUE,
        store_id       TEXT NOT NULL,
        old_merchant_id TEXT,
        old_agent_id   TEXT,
        new_merchant_id TEXT NOT NULL,
        new_agent_id   TEXT,
        transfer_mode  TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_transfers_store ON store_transfers(store_id, effective_from)",
    """
    CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id    TEXT PRIMARY KEY,
        entity_id        TEXT NOT NULL,
        amount_minor     INTEGER NOT NULL DEFAULT 0,
        currency         TEXT NOT NULL,
        decimals         INTEGER NOT NULL DEFAULT 2,
        payout_currency  TEXT NOT NULL,
        payout_decimals  INTEGER NOT NULL DEFAULT 2,
        payout_minor     INTEGER NOT NULL DEFAULT 0,
        status           TEXT NOT NULL DEFAULT 'PENDING',
        requested_at     TEXT,
        recorded_at      TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_withdrawals_pending ON withdrawals(entity_id, status, payout_currency)",
    """
    CREATE TABLE IF NOT EXISTS bank_statements (
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_txn_id  TEXT NOT NULL UNIQUE,
        batch_id     TEXT,
        entity_id    TEXT NOT NULL,
        currency     TEXT NOT NULL,
        decimals     INTEGER NOT NULL DEFAULT 2,
        paid_minor   INTEGER NOT NULL DEFAULT 0,
        fee_minor    INTEGER NOT NULL DEFAULT 0,
        paid_at      TEXT,
        status       TEXT NOT NULL DEFAULT 'UNMATCHED',
        matched_ids  TEXT,
        recorded_at  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_statements (
        bank_txn_id  TEXT PRIMARY KEY,
        payload_json TEXT NOT NULL,
        received_at  TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_returns (
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        return_id      TEXT NOT NULL UNIQUE,
        withdrawal_id  TEXT NOT NULL,
        entity_id      TEXT NOT NULL,
        currency       TEXT NOT NULL,
        decimals       INTEGER NOT NULL DEFAULT 2,
        return_fee_minor INTEGER NOT NULL DEFAULT 0,
        reason         TEXT,
        returned_at    TEXT,
        recorded_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS accounting_periods (
        country      TEXT NOT NULL,
        period       TEXT NOT NULL,
        closed       INTEGER NOT NULL DEFAULT 0,
        closed_at    TEXT,
        entry_count  INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (country, period)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rebate_recalcs (
        recalc_id    TEXT NOT NULL,
        country      TEXT,
        year         INTEGER,
        payload_json TEXT,
        recorded_at  TEXT,
        PRIMARY KEY (recalc_id)
    )
    """,
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(r[1]) for r in rows}


def apply_schema(conn: sqlite3.Connection) -> None:
    """幂等建表 + 增量补列，任何已有数据一律保留。"""
    for stmt in _DDL:
        conn.execute(stmt)
    for table, patches in _COLUMN_PATCHES.items():
        try:
            existing = _table_columns(conn, table)
        except Exception:  # pragma: no cover - 表不存在时上面的 DDL 已创建
            continue
        for column, ddl in patches:
            if column not in existing:
                conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {ddl}')
    conn.execute(
        "INSERT INTO meta_kv(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
