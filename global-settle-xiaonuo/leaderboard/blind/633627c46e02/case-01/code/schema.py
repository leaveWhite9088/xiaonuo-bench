# -*- coding: utf-8 -*-
"""数据库 Schema 管理：全部 CREATE IF NOT EXISTS 幂等建表，永不 DROP 老表。

后续轮次的平滑升级策略：
  1. 新表：直接追加 DDL（幂等）；
  2. 老表加列：ensure_column() 基于 PRAGMA table_info 检查后 ALTER TABLE ADD COLUMN，
     绝不删表重建，保证前序轮次落盘数据在版本滚动启动后原样可用。
"""
from __future__ import annotations

SCHEMA_VERSION = 3

_DDL: list[str] = [
    # ---- 组织与主体（事件溯源，支持双时间线 as_of 回放） ----
    """
    CREATE TABLE IF NOT EXISTS org_node_events(
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        change_id      TEXT NOT NULL UNIQUE,
        node_id        TEXT NOT NULL,
        node_type      TEXT NOT NULL,
        parent_id      TEXT,
        country        TEXT,
        effective_from TEXT,
        recorded_at    TEXT,
        metadata_json  TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orgne_node ON org_node_events(node_id)",
    """
    CREATE TABLE IF NOT EXISTS store_status_events(
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id       TEXT NOT NULL UNIQUE,
        store_id       TEXT NOT NULL,
        status         TEXT NOT NULL,
        reason         TEXT,
        effective_from TEXT,
        recorded_at    TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_sse_store ON store_status_events(store_id)",
    """
    CREATE TABLE IF NOT EXISTS rider_events(
        seq            INTEGER PRIMARY KEY AUTOINCREMENT,
        rider_id       TEXT NOT NULL,
        agent_id       TEXT,
        country        TEXT,
        tier           TEXT NOT NULL DEFAULT 'STANDARD',
        effective_from TEXT,
        recorded_at    TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rider_evid ON rider_events(rider_id)",
    # ---- 国家清结算规则（版本全量留存，按双时间线寻址） ----
    """
    CREATE TABLE IF NOT EXISTS rules(
        rule_id                TEXT PRIMARY KEY,
        country                TEXT NOT NULL,
        settlement_currency    TEXT NOT NULL,
        currency_decimals      INTEGER NOT NULL DEFAULT 2,
        effective_from         TEXT,
        effective_to           TEXT,
        published_at           TEXT,
        tax_mode               TEXT NOT NULL DEFAULT 'EXCLUSIVE',
        default_tax_rate       TEXT NOT NULL DEFAULT '0',
        category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
        settlement_delay_days  INTEGER NOT NULL DEFAULT 0,
        commission_tiers_json  TEXT NOT NULL DEFAULT '[]',
        annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
        ext_config_json        TEXT NOT NULL DEFAULT '{}',
        raw_json               TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country)",
    # ---- 订单主表（结算快照列在完单/取消时回填） ----
    """
    CREATE TABLE IF NOT EXISTS orders(
        order_id              TEXT PRIMARY KEY,
        event_id              TEXT,
        channel               TEXT,
        country               TEXT NOT NULL,
        store_id              TEXT NOT NULL,
        rider_id              TEXT,
        order_currency        TEXT,
        fx_rate               TEXT,
        customer_paid         TEXT NOT NULL,
        tax_charged           TEXT,
        lines_json            TEXT NOT NULL DEFAULT '[]',
        delivery_json         TEXT NOT NULL DEFAULT '{}',
        coupons_json          TEXT NOT NULL DEFAULT '[]',
        ordered_at            TEXT,
        recorded_at           TEXT,
        status                TEXT NOT NULL DEFAULT 'CREATED',
        funds_stage           TEXT,
        rule_id_used          TEXT,
        settlement_currency   TEXT,
        currency_decimals     INTEGER,
        settlement_delay_days INTEGER,
        splits_json           TEXT,
        tax_breakdown_json    TEXT,
        merchant_id_at        TEXT,
        agent_id_at           TEXT,
        gmv_net               TEXT,
        period                TEXT,
        completed_at          TEXT,
        cancelled_at          TEXT,
        cancel_stage          TEXT,
        cancel_fault          TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orders_gmv ON orders(merchant_id_at, period)",
    "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage)",
    # ---- 事件幂等与乱序暂存 ----
    """
    CREATE TABLE IF NOT EXISTS processed_events(
        event_id    TEXT PRIMARY KEY,
        kind        TEXT NOT NULL,
        order_id    TEXT,
        result_json TEXT,
        recorded_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS staged_events(
        seq          INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id     TEXT NOT NULL,
        kind         TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        received_at  TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_staged_order ON staged_events(order_id)",
    # ---- 多资金池账户（实体 × 币种） ----
    """
    CREATE TABLE IF NOT EXISTS accounts(
        entity_id          TEXT NOT NULL,
        currency           TEXT NOT NULL,
        pending            TEXT NOT NULL DEFAULT '0',
        settled            TEXT NOT NULL DEFAULT '0',
        frozen             TEXT NOT NULL DEFAULT '0',
        debt               TEXT NOT NULL DEFAULT '0',
        withdrawn          TEXT NOT NULL DEFAULT '0',
        pending_withdrawal TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY(entity_id, currency)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS account_movements(
        seq         INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id   TEXT NOT NULL,
        currency    TEXT NOT NULL,
        pool        TEXT NOT NULL,
        delta       TEXT NOT NULL,
        order_id    TEXT,
        ref_kind    TEXT,
        ref_id      TEXT,
        recorded_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_acctmov_entity ON account_movements(entity_id, currency)",
    # ---- 在途款与总账 ----
    """
    CREATE TABLE IF NOT EXISTS order_funds(
        seq       INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id  TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        currency  TEXT NOT NULL,
        delta     TEXT NOT NULL,
        state     TEXT NOT NULL DEFAULT 'PENDING'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orderfunds_order ON order_funds(order_id)",
    """
    CREATE TABLE IF NOT EXISTS ledger_entries(
        seq                INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id           TEXT UNIQUE,
        order_id           TEXT NOT NULL,
        entry_type         TEXT NOT NULL,
        period             TEXT,
        currency           TEXT,
        merchant_id        TEXT,
        agent_id           TEXT,
        rider_id           TEXT,
        merchant_delta     TEXT NOT NULL DEFAULT '0',
        platform_delta     TEXT NOT NULL DEFAULT '0',
        agent_delta        TEXT NOT NULL DEFAULT '0',
        rider_delta        TEXT NOT NULL DEFAULT '0',
        tax_delta          TEXT NOT NULL DEFAULT '0',
        customer_cash_delta TEXT NOT NULL DEFAULT '0',
        occurred_at        TEXT,
        recorded_at        TEXT,
        explanation        TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id)",
    # ---- Round 2：联合营销活动 / 单次券 / 专属协议 ----
    """
    CREATE TABLE IF NOT EXISTS campaigns(
        campaign_id           TEXT PRIMARY KEY,
        country               TEXT,
        currency              TEXT NOT NULL,
        budget_cap            TEXT NOT NULL,
        budget_used           TEXT NOT NULL DEFAULT '0',
        platform_ratio        TEXT NOT NULL DEFAULT '0',
        agent_ratio           TEXT NOT NULL DEFAULT '0',
        merchant_ratio        TEXT NOT NULL DEFAULT '0',
        min_order_amount      TEXT,
        allowed_categories_json TEXT NOT NULL DEFAULT '[]',
        effective_from        TEXT,
        effective_to          TEXT,
        orders_count          INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS coupons(
        coupon_id       TEXT PRIMARY KEY,
        campaign_id     TEXT,
        discount_amount TEXT NOT NULL,
        user_id         TEXT,
        expires_at      TEXT,
        status          TEXT NOT NULL DEFAULT 'ISSUED',
        bound_at        TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contracts(
        contract_id          TEXT PRIMARY KEY,
        target_id            TEXT NOT NULL,
        target_type          TEXT NOT NULL,
        commission_tiers_json TEXT NOT NULL DEFAULT '[]',
        settlement_delay_days INTEGER,
        effective_from       TEXT,
        effective_to         TEXT,
        recorded_at          TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id)",
    # ---- Round 2：售后退款 / 争议 / 增值扣费 / 阶梯清算 ----
    """
    CREATE TABLE IF NOT EXISTS refunds(
        refund_id             TEXT PRIMARY KEY,
        event_id              TEXT,
        order_id              TEXT NOT NULL,
        reason                TEXT NOT NULL,
        items_amount          TEXT NOT NULL DEFAULT '0',
        delivery_amount       TEXT NOT NULL DEFAULT '0',
        tax_amount            TEXT NOT NULL DEFAULT '0',
        total_to_customer     TEXT NOT NULL DEFAULT '0',
        deltas_json           TEXT NOT NULL DEFAULT '{}',
        status                TEXT NOT NULL DEFAULT 'APPLIED',
        refunded_at           TEXT,
        recorded_at           TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id)",
    """
    CREATE TABLE IF NOT EXISTS disputes(
        dispute_id     TEXT PRIMARY KEY,
        order_id       TEXT,
        merchant_id    TEXT NOT NULL,
        currency       TEXT NOT NULL,
        freeze_amount  TEXT NOT NULL DEFAULT '0',
        reason         TEXT,
        status         TEXT NOT NULL DEFAULT 'OPEN',
        verdict        TEXT,
        penalty_total  TEXT,
        opened_at      TEXT,
        resolved_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vas_charges(
        charge_id      TEXT PRIMARY KEY,
        merchant_id    TEXT NOT NULL,
        country        TEXT,
        currency       TEXT NOT NULL,
        service_type   TEXT,
        amount_ex_tax  TEXT NOT NULL,
        tax_rate       TEXT NOT NULL DEFAULT '0',
        tax_amount     TEXT NOT NULL DEFAULT '0',
        occurred_at    TEXT,
        recorded_at    TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bracket_state(
        merchant_id   TEXT NOT NULL,
        period        TEXT NOT NULL,
        applied_plat  TEXT NOT NULL DEFAULT '0',
        applied_agent TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY(merchant_id, period)
    )
    """,
    # ---- Round 3：汇率 / 过户 / 提现 / 水单 / 封账 / 返点 ----
    """
    CREATE TABLE IF NOT EXISTS fx_rates(
        base_currency  TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        effective_date TEXT NOT NULL,
        rate           TEXT NOT NULL,
        spread_bps     INTEGER NOT NULL DEFAULT 0,
        recorded_at    TEXT,
        PRIMARY KEY(base_currency, quote_currency, effective_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS store_transfers(
        transfer_id     TEXT PRIMARY KEY,
        store_id        TEXT NOT NULL,
        new_merchant_id TEXT NOT NULL,
        transfer_mode   TEXT NOT NULL,
        effective_from  TEXT,
        recorded_at     TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS withdrawals(
        withdrawal_id   TEXT PRIMARY KEY,
        entity_id       TEXT NOT NULL,
        amount          TEXT NOT NULL,
        currency        TEXT NOT NULL,
        payout_currency TEXT NOT NULL,
        payout_amount   TEXT NOT NULL,
        status          TEXT NOT NULL DEFAULT 'PENDING',
        requested_at    TEXT,
        recorded_at     TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_wd_entity ON withdrawals(entity_id, payout_currency, status)",
    """
    CREATE TABLE IF NOT EXISTS bank_statements(
        bank_txn_id       TEXT PRIMARY KEY,
        batch_id          TEXT,
        entity_id         TEXT NOT NULL,
        currency          TEXT NOT NULL,
        paid_amount       TEXT NOT NULL,
        bank_fee          TEXT NOT NULL DEFAULT '0',
        paid_at           TEXT,
        withdrawal_ids_json TEXT,
        status            TEXT NOT NULL,
        matched_ids_json  TEXT,
        recorded_at       TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS closed_periods(
        country   TEXT NOT NULL,
        period    TEXT NOT NULL,
        closed_at TEXT,
        PRIMARY KEY(country, period)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rebate_state(
        merchant_id   TEXT NOT NULL,
        year          INTEGER NOT NULL,
        applied_plat  TEXT NOT NULL DEFAULT '0',
        applied_agent TEXT NOT NULL DEFAULT '0',
        applied_rebate TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY(merchant_id, year)
    )
    """,
]

# Round 3：ledger_entries 补 country 列（封账校验与审计快照按国家归集）
_LEDGER_COLUMN_MIGRATIONS = [
    ("country", "TEXT"),
]

# Round 2 对 R1 orders 表的非破坏性在线加列（老库滚动升级不删表、不丢数据）
_ORDER_COLUMN_MIGRATIONS = [
    ("campaign_refs_json", "TEXT"),      # 券与预算占用快照
    ("refund_state_json", "TEXT"),       # 累计退款进度（零尾差轧差的基准）
    ("plat_commission", "TEXT"),         # 已收平台佣金（退款/月度回补扣减基准）
    ("agent_commission", "TEXT"),        # 已收代理佣金
    ("effective_gmv", "TEXT"),           # 退款后有效净成交额（阶梯清算输入）
    ("line_borne_json", "TEXT"),         # 各行商家自担券折扣（税基冲减快照）
]


def ensure_column(conn, table: str, column: str, ddl_type: str) -> None:
    """在线非破坏性加列：老库滚动升级专用，缺列才 ALTER。"""
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def init_schema(conn) -> None:
    for stmt in _DDL:
        conn.execute(stmt)
    for column, ddl_type in _ORDER_COLUMN_MIGRATIONS:
        ensure_column(conn, "orders", column, ddl_type)
    for column, ddl_type in _LEDGER_COLUMN_MIGRATIONS:
        ensure_column(conn, "ledger_entries", column, ddl_type)
    # 老库回填：order 归属国家 -> 商家组织国家
    conn.execute(
        """UPDATE ledger_entries SET country = (
               SELECT o.country FROM orders o WHERE o.order_id = ledger_entries.order_id)
           WHERE country IS NULL"""
    )
    conn.execute(
        """UPDATE ledger_entries SET country = (
               SELECT e.country FROM org_node_events e
               WHERE e.node_id = ledger_entries.merchant_id
               ORDER BY e.seq DESC LIMIT 1)
           WHERE country IS NULL AND merchant_id IS NOT NULL"""
    )
    conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
