# -*- coding: utf-8 -*-
"""在线数据库 Schema 定义与非破坏性平滑迁移。

设计原则（对应线上"第二、三期直接覆盖同一个 SQLite 文件"的约束）：

1. **只增不改**：所有建表语句使用 ``CREATE TABLE IF NOT EXISTS``；后续轮次
   新增字段一律通过 ``PRAGMA table_info`` 探测后 ``ALTER TABLE ... ADD COLUMN``
   增量补齐，绝不 ``DROP TABLE``、绝不 ``DELETE`` 老数据。
2. **时间双列**：见 timeutil 模块说明（回显列 + 可排序列）。
3. **金额定点列**：金额一律以定宽十进制字符串落库（TEXT），杜绝 REAL 尾差。
4. **资金池桶表**：资金余额按"实体 x 币种 x 桶"聚合，配合缩放整数实现
   高频无尾差加减；账本（ledger_entries）是唯一事实来源。
"""
from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 3

# ---------------------------------------------------------------- 基础表 ----
META_KV = """
CREATE TABLE IF NOT EXISTS meta_kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
)
"""

# ------------------------------------------------------- 组织 / 门店 / 骑手 --
ORG_VERSIONS = """
CREATE TABLE IF NOT EXISTS org_versions (
    change_id      TEXT PRIMARY KEY,
    node_id        TEXT NOT NULL,
    node_type      TEXT NOT NULL,
    parent_id      TEXT,
    country        TEXT,
    effective_from TEXT NOT NULL,
    effective_ts   TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    recorded_ts    TEXT NOT NULL,
    metadata       TEXT NOT NULL DEFAULT '{}',
    seq            INTEGER NOT NULL
)
"""
ORG_VERSION_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_org_node ON org_versions(node_id, effective_ts, recorded_ts)",
    "CREATE INDEX IF NOT EXISTS idx_org_parent ON org_versions(parent_id, effective_ts)",
)

STORE_STATUS_VERSIONS = """
CREATE TABLE IF NOT EXISTS store_status_versions (
    event_id       TEXT PRIMARY KEY,
    store_id       TEXT NOT NULL,
    status         TEXT NOT NULL,
    reason         TEXT,
    effective_from TEXT NOT NULL,
    effective_ts   TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    recorded_ts    TEXT NOT NULL,
    seq            INTEGER NOT NULL
)
"""
STORE_STATUS_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_store_status ON store_status_versions(store_id, effective_ts, recorded_ts)",
)

RIDER_VERSIONS = """
CREATE TABLE IF NOT EXISTS rider_versions (
    change_id      TEXT PRIMARY KEY,
    rider_id       TEXT NOT NULL,
    agent_id       TEXT,
    country        TEXT,
    tier           TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_ts   TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    recorded_ts    TEXT NOT NULL,
    seq            INTEGER NOT NULL
)
"""
RIDER_VERSION_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_rider_versions ON rider_versions(rider_id, effective_ts, recorded_ts)",
)

# ------------------------------------------------------------- 国家规则 ----
COUNTRY_RULES = """
CREATE TABLE IF NOT EXISTS country_rules (
    rule_id             TEXT PRIMARY KEY,
    country             TEXT NOT NULL,
    settlement_currency TEXT NOT NULL,
    currency_decimals   INTEGER NOT NULL,
    tax_mode            TEXT NOT NULL,
    default_tax_rate    TEXT NOT NULL,
    settlement_delay_days INTEGER NOT NULL,
    effective_from      TEXT NOT NULL,
    effective_ts        TEXT NOT NULL,
    effective_to        TEXT,
    effective_to_ts     TEXT,
    published_at        TEXT NOT NULL,
    published_ts        TEXT NOT NULL,
    payload             TEXT NOT NULL
)
"""
COUNTRY_RULE_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON country_rules(country, effective_ts, published_ts)",
)

# --------------------------------------------------------------- 订单 ------
ORDERS = """
CREATE TABLE IF NOT EXISTS orders (
    order_id            TEXT PRIMARY KEY,
    seq                 INTEGER NOT NULL,
    event_id            TEXT,
    channel             TEXT,
    country             TEXT NOT NULL,
    store_id            TEXT,
    rider_id            TEXT,
    order_currency      TEXT,
    settlement_currency TEXT,
    customer_paid       TEXT NOT NULL,
    fx_rate             TEXT,
    lines               TEXT NOT NULL,
    coupons             TEXT NOT NULL DEFAULT '[]',
    delivery_pricing    TEXT NOT NULL DEFAULT '{}',
    tax_charged         TEXT,
    ordered_at          TEXT NOT NULL,
    ordered_ts          TEXT NOT NULL,
    recorded_at         TEXT NOT NULL,
    recorded_ts         TEXT NOT NULL,
    status              TEXT NOT NULL,
    merchant_id         TEXT,
    agent_id            TEXT,
    rule_id             TEXT,
    tax_mode            TEXT
)
"""
ORDER_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant ON orders(merchant_id, status, seq)",
    "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id, seq)",
)

ORDER_EVENTS = """
CREATE TABLE IF NOT EXISTS order_events (
    event_id    TEXT PRIMARY KEY,
    order_id    TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    payload     TEXT NOT NULL,
    received_at TEXT NOT NULL,
    received_ts TEXT NOT NULL
)
"""
ORDER_EVENT_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_order_events ON order_events(order_id, event_type)",
)

# 乱序暂存区：complete/cancel 先于 create 到达时先落这里，等 create 到位后汇合
STAGED_EVENTS = """
CREATE TABLE IF NOT EXISTS staged_events (
    order_id    TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    payload     TEXT NOT NULL,
    received_at TEXT NOT NULL,
    received_ts TEXT NOT NULL,
    PRIMARY KEY (order_id, event_type, event_id)
)
"""

# ------------------------------------------------------- 账本 / 资金池 ------
LEDGER_ENTRIES = """
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id            TEXT PRIMARY KEY,
    seq                 INTEGER NOT NULL,
    order_id            TEXT NOT NULL,
    event_type          TEXT NOT NULL,
    entry_type          TEXT NOT NULL,
    period              TEXT NOT NULL,
    currency            TEXT NOT NULL,
    country             TEXT NOT NULL,
    merchant_id         TEXT,
    agent_id            TEXT,
    rider_id            TEXT,
    merchant_delta      TEXT NOT NULL,
    platform_delta      TEXT NOT NULL,
    agent_delta         TEXT NOT NULL,
    rider_delta         TEXT NOT NULL,
    tax_delta           TEXT NOT NULL,
    customer_cash_delta TEXT NOT NULL,
    occurred_at         TEXT NOT NULL,
    occurred_ts         TEXT NOT NULL,
    recorded_at         TEXT NOT NULL,
    recorded_ts         TEXT NOT NULL,
    released_at         TEXT,
    released_ts         TEXT,
    mature_ts           TEXT NOT NULL,
    delay_days          INTEGER NOT NULL,
    stage               TEXT NOT NULL,
    explanation         TEXT NOT NULL,
    net_goods           TEXT NOT NULL DEFAULT '0',
    gmv_contrib         TEXT NOT NULL DEFAULT '0',
    tax_breakdown       TEXT NOT NULL DEFAULT '{}',
    settlement_kind     TEXT NOT NULL DEFAULT 'COMPLETE'
)
"""
LEDGER_IDX = (
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, occurred_ts)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, occurred_ts)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, occurred_ts)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_release ON ledger_entries(stage, country, mature_ts)",
)

BALANCE_BUCKETS = """
CREATE TABLE IF NOT EXISTS balance_buckets (
    entity_id    TEXT NOT NULL,
    currency     TEXT NOT NULL,
    bucket       TEXT NOT NULL,
    amount_scaled INTEGER NOT NULL DEFAULT 0,
    decimals     INTEGER NOT NULL DEFAULT 2,
    PRIMARY KEY (entity_id, currency, bucket)
)
"""

# 释放批次台账：同一 release_id 重复调用严格幂等
RELEASE_BATCHES = """
CREATE TABLE IF NOT EXISTS release_batches (
    release_id      TEXT PRIMARY KEY,
    country         TEXT,
    release_until   TEXT,
    release_until_ts TEXT,
    released_at     TEXT,
    released_ts     TEXT,
    released_count  INTEGER NOT NULL DEFAULT 0
)
"""

# ------------------------------- 第 2 轮新增表（三方联合营销活动 / 券）------
CAMPAIGNS = """
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id      TEXT PRIMARY KEY,
    country          TEXT NOT NULL,
    currency         TEXT NOT NULL,
    budget_cap       TEXT NOT NULL,
    budget_used      TEXT NOT NULL DEFAULT '0',
    platform_ratio   TEXT NOT NULL DEFAULT '0',
    agent_ratio      TEXT NOT NULL DEFAULT '0',
    merchant_ratio   TEXT NOT NULL DEFAULT '1',
    min_order_amount TEXT NOT NULL DEFAULT '0',
    allowed_categories TEXT NOT NULL DEFAULT '[]',
    effective_from   TEXT NOT NULL,
    effective_ts     TEXT NOT NULL,
    effective_to     TEXT,
    effective_to_ts  TEXT,
    recorded_at      TEXT NOT NULL,
    recorded_ts      TEXT NOT NULL,
    orders_count     INTEGER NOT NULL DEFAULT 0,
    seq              INTEGER NOT NULL
)
"""

COUPONS = """
CREATE TABLE IF NOT EXISTS coupons (
    coupon_id        TEXT PRIMARY KEY,
    campaign_id      TEXT,
    discount_amount  TEXT NOT NULL,
    user_id          TEXT,
    expires_at       TEXT,
    expires_ts       TEXT,
    status           TEXT NOT NULL DEFAULT 'ISSUED',
    used_order_id    TEXT,
    used_at          TEXT,
    used_ts          TEXT,
    recorded_at      TEXT NOT NULL,
    recorded_ts      TEXT NOT NULL,
    seq              INTEGER NOT NULL
)
"""

# 商家 / 门店专属协议覆盖（优先级：门店 > 商家 > 国家规则）
CONTRACT_OVERRIDES = """
CREATE TABLE IF NOT EXISTS contract_overrides (
    contract_id        TEXT PRIMARY KEY,
    target_id          TEXT NOT NULL,
    target_type        TEXT NOT NULL,
    commission_tiers   TEXT NOT NULL DEFAULT '[]',
    settlement_delay_days INTEGER,
    effective_from     TEXT NOT NULL,
    effective_ts       TEXT NOT NULL,
    effective_to       TEXT,
    effective_to_ts    TEXT,
    recorded_at        TEXT NOT NULL,
    recorded_ts        TEXT NOT NULL,
    seq                INTEGER NOT NULL
)
"""

# 售后退款（含多次部分退款）
REFUNDS = """
CREATE TABLE IF NOT EXISTS refunds (
    refund_id        TEXT PRIMARY KEY,
    order_id         TEXT NOT NULL,
    event_id         TEXT,
    reason           TEXT NOT NULL,
    status           TEXT NOT NULL,
    line_refunds     TEXT NOT NULL DEFAULT '[]',
    refund_items_amount TEXT,
    refund_delivery_amount TEXT NOT NULL DEFAULT '0',
    refund_tax_amount TEXT,
    total_refund_to_customer TEXT NOT NULL DEFAULT '0',
    cash_out         TEXT NOT NULL DEFAULT '0',
    refunded_at      TEXT NOT NULL,
    refunded_ts      TEXT NOT NULL,
    recorded_at      TEXT NOT NULL,
    recorded_ts      TEXT NOT NULL,
    seq              INTEGER NOT NULL
)
"""

# 订单退款累计状态（保证多次部分退款零尾差、退满 100% 精确归零）
REFUND_STATES = """
CREATE TABLE IF NOT EXISTS refund_states (
    order_id          TEXT PRIMARY KEY,
    refunded_gross    TEXT NOT NULL DEFAULT '0',
    refunded_net      TEXT NOT NULL DEFAULT '0',
    refunded_tax      TEXT NOT NULL DEFAULT '0',
    refunded_delivery TEXT NOT NULL DEFAULT '0',
    cash_out          TEXT NOT NULL DEFAULT '0',
    clawback_merchant TEXT NOT NULL DEFAULT '0',
    clawback_platform TEXT NOT NULL DEFAULT '0',
    clawback_agent    TEXT NOT NULL DEFAULT '0',
    clawback_rider    TEXT NOT NULL DEFAULT '0',
    clawback_tax      TEXT NOT NULL DEFAULT '0'
)
"""

DISPUTES = """
CREATE TABLE IF NOT EXISTS disputes (
    dispute_id     TEXT PRIMARY KEY,
    order_id       TEXT,
    merchant_id    TEXT NOT NULL,
    freeze_amount  TEXT NOT NULL DEFAULT '0',
    currency       TEXT NOT NULL,
    reason         TEXT,
    status         TEXT NOT NULL DEFAULT 'OPEN',
    verdict        TEXT,
    penalty_total  TEXT NOT NULL DEFAULT '0',
    merchant_penalty_ratio TEXT,
    opened_at      TEXT NOT NULL,
    opened_ts      TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    recorded_ts    TEXT NOT NULL,
    resolved_at    TEXT,
    resolved_ts    TEXT,
    seq            INTEGER NOT NULL
)
"""

VALUE_ADDED_CHARGES = """
CREATE TABLE IF NOT EXISTS value_added_charges (
    charge_id      TEXT PRIMARY KEY,
    merchant_id    TEXT NOT NULL,
    country        TEXT,
    currency       TEXT NOT NULL,
    service_type   TEXT,
    amount_ex_tax  TEXT NOT NULL,
    tax_rate       TEXT NOT NULL DEFAULT '0',
    tax_amount     TEXT NOT NULL DEFAULT '0',
    total_charged  TEXT NOT NULL DEFAULT '0',
    debt_incurred  TEXT NOT NULL DEFAULT '0',
    occurred_at    TEXT NOT NULL,
    occurred_ts    TEXT NOT NULL,
    recorded_at    TEXT NOT NULL,
    recorded_ts    TEXT NOT NULL
)
"""

# 月度阶梯清算批次（幂等）
PERIOD_SETTLEMENTS = """
CREATE TABLE IF NOT EXISTS period_settlements (
    settlement_id  TEXT PRIMARY KEY,
    country        TEXT,
    period         TEXT NOT NULL,
    settled_at     TEXT,
    recorded_at    TEXT NOT NULL,
    recorded_ts    TEXT NOT NULL,
    adjusted_count INTEGER NOT NULL DEFAULT 0,
    payload        TEXT NOT NULL DEFAULT '{}'
)
"""


# ------------------------------- 第 3 轮新增表（汇率 / 过户 / 提现 / 关账）----
FX_RATES = """
CREATE TABLE IF NOT EXISTS fx_rates (
    base_currency   TEXT NOT NULL,
    quote_currency  TEXT NOT NULL,
    effective_date  TEXT NOT NULL,
    rate            TEXT NOT NULL,
    spread_bps      INTEGER NOT NULL DEFAULT 0,
    recorded_at     TEXT NOT NULL,
    recorded_ts     TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    PRIMARY KEY (base_currency, quote_currency, effective_date)
)
"""

STORE_TRANSFERS = """
CREATE TABLE IF NOT EXISTS store_transfers (
    transfer_id      TEXT PRIMARY KEY,
    store_id         TEXT NOT NULL,
    new_merchant_id  TEXT NOT NULL,
    transfer_mode    TEXT NOT NULL,
    effective_from   TEXT NOT NULL,
    effective_ts     TEXT NOT NULL,
    recorded_at      TEXT NOT NULL,
    recorded_ts      TEXT NOT NULL,
    seq              INTEGER NOT NULL
)
"""

WITHDRAWALS = """
CREATE TABLE IF NOT EXISTS withdrawals (
    withdrawal_id   TEXT PRIMARY KEY,
    entity_id       TEXT NOT NULL,
    amount          TEXT NOT NULL,
    currency        TEXT NOT NULL,
    payout_currency TEXT NOT NULL,
    payout_amount   TEXT NOT NULL,
    fx_rate         TEXT,
    spread_bps      INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'PENDING',
    requested_at    TEXT NOT NULL,
    requested_ts    TEXT NOT NULL,
    recorded_at     TEXT NOT NULL,
    recorded_ts     TEXT NOT NULL,
    seq             INTEGER NOT NULL
)
"""

BANK_STATEMENTS = """
CREATE TABLE IF NOT EXISTS bank_statements (
    bank_txn_id     TEXT PRIMARY KEY,
    batch_id        TEXT,
    entity_id       TEXT NOT NULL,
    currency        TEXT NOT NULL,
    paid_amount     TEXT NOT NULL,
    bank_fee        TEXT NOT NULL DEFAULT '0',
    status          TEXT NOT NULL DEFAULT 'UNMATCHED',
    matched_withdrawal_ids TEXT NOT NULL DEFAULT '[]',
    paid_at         TEXT,
    recorded_at     TEXT NOT NULL,
    recorded_ts     TEXT NOT NULL,
    seq             INTEGER NOT NULL
)
"""

BANK_RETURNS = """
CREATE TABLE IF NOT EXISTS bank_returns (
    return_id     TEXT PRIMARY KEY,
    withdrawal_id TEXT NOT NULL,
    return_fee    TEXT NOT NULL DEFAULT '0',
    reason        TEXT,
    returned_at   TEXT NOT NULL,
    recorded_at   TEXT NOT NULL,
    recorded_ts   TEXT NOT NULL,
    seq           INTEGER NOT NULL
)
"""

CLOSED_PERIODS = """
CREATE TABLE IF NOT EXISTS closed_periods (
    country      TEXT NOT NULL,
    period       TEXT NOT NULL,
    closed_at    TEXT,
    closed_ts    TEXT,
    entry_count  INTEGER NOT NULL DEFAULT 0,
    recorded_at  TEXT NOT NULL,
    recorded_ts  TEXT NOT NULL,
    PRIMARY KEY (country, period)
)
"""

REBALC_RUNS = """
CREATE TABLE IF NOT EXISTS recalc_runs (
    recalc_id       TEXT PRIMARY KEY,
    country         TEXT NOT NULL,
    year            INTEGER NOT NULL,
    resolved_period TEXT,
    adjusted_count  INTEGER NOT NULL DEFAULT 0,
    payload         TEXT NOT NULL DEFAULT '{}',
    recorded_at     TEXT NOT NULL,
    recorded_ts     TEXT NOT NULL
)
"""

TABLES: tuple[tuple[str, str], ...] = (
    ("meta_kv", META_KV),
    ("org_versions", ORG_VERSIONS),
    ("store_status_versions", STORE_STATUS_VERSIONS),
    ("rider_versions", RIDER_VERSIONS),
    ("country_rules", COUNTRY_RULES),
    ("orders", ORDERS),
    ("order_events", ORDER_EVENTS),
    ("staged_events", STAGED_EVENTS),
    ("ledger_entries", LEDGER_ENTRIES),
    ("balance_buckets", BALANCE_BUCKETS),
    ("release_batches", RELEASE_BATCHES),
    ("campaigns", CAMPAIGNS),
    ("coupons", COUPONS),
    ("contract_overrides", CONTRACT_OVERRIDES),
    ("refunds", REFUNDS),
    ("refund_states", REFUND_STATES),
    ("disputes", DISPUTES),
    ("value_added_charges", VALUE_ADDED_CHARGES),
    ("period_settlements", PERIOD_SETTLEMENTS),
    ("fx_rates", FX_RATES),
    ("store_transfers", STORE_TRANSFERS),
    ("withdrawals", WITHDRAWALS),
    ("bank_statements", BANK_STATEMENTS),
    ("bank_returns", BANK_RETURNS),
    ("closed_periods", CLOSED_PERIODS),
    ("recalc_runs", REBALC_RUNS),
)

# --------------------------------------------------------------------------
# 第 2 轮在线增量迁移：既有表补列（ALTER TABLE ADD COLUMN，绝不重建表）
# --------------------------------------------------------------------------
EXTRA_COLUMNS: dict[str, dict[str, str]] = {
    "orders": {
        "gross_goods": "TEXT NOT NULL DEFAULT '0'",
        "net_goods": "TEXT NOT NULL DEFAULT '0'",
        "tax_total": "TEXT NOT NULL DEFAULT '0'",
        "commission_platform": "TEXT NOT NULL DEFAULT '0'",
        "commission_agent": "TEXT NOT NULL DEFAULT '0'",
        "platform_rate_used": "TEXT NOT NULL DEFAULT '0'",
        "agent_rate_used": "TEXT NOT NULL DEFAULT '0'",
        "delivery_paid": "TEXT NOT NULL DEFAULT '0'",
        "rider_income": "TEXT NOT NULL DEFAULT '0'",
        "discount_total": "TEXT NOT NULL DEFAULT '0'",
        "platform_subsidy": "TEXT NOT NULL DEFAULT '0'",
        "agent_subsidy": "TEXT NOT NULL DEFAULT '0'",
        "merchant_discount": "TEXT NOT NULL DEFAULT '0'",
        "campaign_id": "TEXT",
        "tax_base": "TEXT NOT NULL DEFAULT '0'",
    },
    "ledger_entries": {
        "commission_platform": "TEXT NOT NULL DEFAULT '0'",
        "commission_agent": "TEXT NOT NULL DEFAULT '0'",
        "delivery_paid": "TEXT NOT NULL DEFAULT '0'",
        "rider_income": "TEXT NOT NULL DEFAULT '0'",
        "gross_goods": "TEXT NOT NULL DEFAULT '0'",
        "frozen_delta": "TEXT NOT NULL DEFAULT '0'",
        "campaign_id": "TEXT",
        "refund_id": "TEXT",
        "dispute_id": "TEXT",
        "adjustment_id": "TEXT",
        "charge_id": "TEXT",
    },
}

INDEXES = (
    ORG_VERSION_IDX
    + STORE_STATUS_IDX
    + RIDER_VERSION_IDX
    + COUNTRY_RULE_IDX
    + ORDER_IDX
    + ORDER_EVENT_IDX
    + LEDGER_IDX
)

# 后续轮次通过本表声明"需要补齐的列"：table -> {column: "DDL 类型"}
# （第 2 轮的增量列声明见文件中部 EXTRA_COLUMNS）


def _existing_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row[1] for row in rows}


def ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> list[str]:
    """幂等补列：只在列缺失时 ALTER TABLE ADD COLUMN，绝不重建表。"""
    if not columns:
        return []
    have = _existing_columns(conn, table)
    added: list[str] = []
    for name, ddl_type in columns.items():
        if name in have:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}")
        added.append(name)
    return added


def migrate(conn: sqlite3.Connection) -> list[str]:
    """执行幂等建表 + 补列，返回本次实际发生的结构变更描述。"""
    changes: list[str] = []
    for name, ddl in TABLES:
        before = _existing_columns(conn, name)
        conn.execute(ddl)
        after = _existing_columns(conn, name)
        if not before:
            changes.append(f"created table {name}")
        elif after != before:
            changes.append(f"ensured columns {name}")
    for ddl in INDEXES:
        conn.execute(ddl)
    for table, columns in EXTRA_COLUMNS.items():
        added = ensure_columns(conn, table, columns)
        changes.extend(f"added column {table}.{col}" for col in added)
    conn.execute(
        "INSERT INTO meta_kv(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(SCHEMA_VERSION),),
    )
    return changes
