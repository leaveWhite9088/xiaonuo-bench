# -*- coding: utf-8 -*-
"""在线平滑 Schema 演进（唯一允许改表结构的地方）。

设计要点：
1. **永不删表清库**：官方终局压测会在同一个 SQLite 文件上依次拉起
   R1 → R2 → R3 代码，中途绝不调用 /admin/reset，因此这里只做
   `CREATE TABLE IF NOT EXISTS` 与 `ALTER TABLE ... ADD COLUMN`。
2. **版本化 + 幂等**：已应用版本号记录在 schema_meta，重复启动不会重复执行；
   列补丁通过 PRAGMA table_info 探测后再补列，老库升级后老行自动得到默认值，
   第 1 轮已落盘的订单/在途款/总账原样保留。
3. 金额一律存十进制字符串（TEXT），禁止用 SQLite 的浮点 SUM 聚合，
   所有求和在 Python 侧用 Decimal 完成。
"""
from __future__ import annotations

SCHEMA_VERSION = 3

_V1 = [
    """CREATE TABLE IF NOT EXISTS org_nodes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL,
        node_type TEXT NOT NULL,
        parent_id TEXT,
        country TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        metadata TEXT,
        change_id TEXT,
        UNIQUE (node_id, effective_from, recorded_at)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_org_node ON org_nodes (node_id, effective_from DESC, recorded_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_org_parent ON org_nodes (parent_id)",
    """CREATE TABLE IF NOT EXISTS store_status_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store_id TEXT NOT NULL,
        event_id TEXT,
        status TEXT NOT NULL,
        reason TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_store_event_id ON store_status_events (event_id)",
    "CREATE INDEX IF NOT EXISTS idx_store_status ON store_status_events (store_id, effective_from DESC, recorded_at DESC)",
    """CREATE TABLE IF NOT EXISTS riders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rider_id TEXT NOT NULL,
        agent_id TEXT,
        country TEXT,
        tier TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_rider ON riders (rider_id, effective_from DESC, recorded_at DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_rider_unique ON riders (rider_id, effective_from, recorded_at)",
    """CREATE TABLE IF NOT EXISTS rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id TEXT NOT NULL UNIQUE,
        country TEXT NOT NULL,
        settlement_currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        published_at TEXT NOT NULL,
        tax_mode TEXT NOT NULL,
        default_tax_rate TEXT NOT NULL,
        category_tax_rates TEXT NOT NULL,
        settlement_delay_days INTEGER NOT NULL,
        commission_tiers TEXT NOT NULL,
        annual_rebate_tiers TEXT,
        ext_config TEXT,
        raw_payload TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_rules ON rules (country, effective_from DESC, published_at DESC)",
    """CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        event_id TEXT,
        channel TEXT,
        country TEXT,
        store_id TEXT,
        rider_id TEXT,
        order_currency TEXT,
        settlement_currency TEXT,
        fx_rate TEXT NOT NULL DEFAULT '1',
        customer_paid TEXT NOT NULL DEFAULT '0',
        order_customer_paid TEXT,
        lines_json TEXT,
        coupons_json TEXT,
        delivery_json TEXT,
        tax_charged TEXT,
        ordered_at TEXT,
        recorded_at TEXT,
        status TEXT NOT NULL DEFAULT 'CREATED',
        rule_id TEXT,
        merchant_id TEXT,
        agent_id TEXT,
        rider_agent_id TEXT,
        goods_gross TEXT,
        goods_net TEXT,
        tax_amount TEXT,
        delivery_fee TEXT,
        tax_breakdown_json TEXT,
        splits_json TEXT,
        detail_json TEXT,
        period TEXT,
        occurred_at TEXT,
        settled_recorded_at TEXT,
        cancel_stage TEXT,
        cancel_fault TEXT,
        funds_stage TEXT NOT NULL DEFAULT 'NONE',
        due_date TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders (country, funds_stage, due_date)",
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant ON orders (merchant_id, period, status)",
    """CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT NOT NULL UNIQUE,
        order_id TEXT,
        entry_type TEXT NOT NULL,
        period TEXT,
        currency TEXT,
        merchant_id TEXT,
        agent_id TEXT,
        rider_id TEXT,
        merchant_delta TEXT NOT NULL DEFAULT '0',
        platform_delta TEXT NOT NULL DEFAULT '0',
        agent_delta TEXT NOT NULL DEFAULT '0',
        rider_delta TEXT NOT NULL DEFAULT '0',
        tax_delta TEXT NOT NULL DEFAULT '0',
        customer_cash_delta TEXT NOT NULL DEFAULT '0',
        occurred_at TEXT,
        recorded_at TEXT,
        explanation TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries (order_id, id)",
    """CREATE TABLE IF NOT EXISTS accounts (
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        pending_balance TEXT NOT NULL DEFAULT '0',
        settled_balance TEXT NOT NULL DEFAULT '0',
        frozen_balance TEXT NOT NULL DEFAULT '0',
        debt_balance TEXT NOT NULL DEFAULT '0',
        withdrawn_total TEXT NOT NULL DEFAULT '0',
        pending_withdrawal TEXT NOT NULL DEFAULT '0',
        updated_at TEXT,
        PRIMARY KEY (entity_id, currency)
    )""",
    """CREATE TABLE IF NOT EXISTS account_movements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        pool TEXT NOT NULL,
        delta TEXT NOT NULL,
        order_id TEXT,
        entry_id TEXT,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_movements ON account_movements (entity_id, currency, pool, recorded_at)",
    """CREATE TABLE IF NOT EXISTS pending_allocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        amount TEXT NOT NULL,
        released INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        released_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_alloc_entity ON pending_allocations (entity_id, currency, released, id)",
    "CREATE INDEX IF NOT EXISTS idx_alloc_order ON pending_allocations (order_id, released)",
    """CREATE TABLE IF NOT EXISTS merchant_gmv (
        merchant_id TEXT NOT NULL,
        period TEXT NOT NULL,
        currency TEXT NOT NULL,
        gmv TEXT NOT NULL,
        updated_at TEXT,
        PRIMARY KEY (merchant_id, period, currency)
    )""",
    """CREATE TABLE IF NOT EXISTS event_dedup (
        event_id TEXT PRIMARY KEY,
        endpoint TEXT,
        order_id TEXT,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS staged_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        event_id TEXT,
        payload_json TEXT NOT NULL,
        recorded_at TEXT,
        applied INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_staged ON staged_events (order_id, applied, id)",
    """CREATE TABLE IF NOT EXISTS releases (
        release_id TEXT PRIMARY KEY,
        country TEXT,
        release_until TEXT,
        recorded_at TEXT,
        released_count INTEGER NOT NULL DEFAULT 0
    )""",
]

_V2 = [
    """CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id TEXT PRIMARY KEY,
        country TEXT,
        currency TEXT,
        budget_cap TEXT NOT NULL DEFAULT '0',
        platform_ratio TEXT NOT NULL DEFAULT '0',
        agent_ratio TEXT NOT NULL DEFAULT '0',
        merchant_ratio TEXT NOT NULL DEFAULT '0',
        min_order_amount TEXT,
        allowed_categories TEXT,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        recorded_at TEXT NOT NULL,
        budget_used TEXT NOT NULL DEFAULT '0',
        orders_count INTEGER NOT NULL DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS coupons (
        coupon_id TEXT PRIMARY KEY,
        campaign_id TEXT,
        discount_amount TEXT,
        user_id TEXT,
        expires_at TEXT,
        status TEXT NOT NULL DEFAULT 'ISSUED',
        used_order_id TEXT,
        recorded_at TEXT,
        used_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_coupons_campaign ON coupons (campaign_id, status)",
    """CREATE TABLE IF NOT EXISTS campaign_usages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id TEXT NOT NULL,
        order_id TEXT NOT NULL,
        coupon_id TEXT,
        discount_amount TEXT NOT NULL DEFAULT '0',
        platform_amount TEXT NOT NULL DEFAULT '0',
        agent_amount TEXT NOT NULL DEFAULT '0',
        merchant_amount TEXT NOT NULL DEFAULT '0',
        refunded INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        refunded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_usage_campaign ON campaign_usages (campaign_id, refunded)",
    "CREATE INDEX IF NOT EXISTS idx_usage_order ON campaign_usages (order_id)",
    """CREATE TABLE IF NOT EXISTS contracts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        contract_id TEXT NOT NULL UNIQUE,
        target_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        commission_tiers TEXT,
        settlement_delay_days INTEGER,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_contracts ON contracts (target_id, effective_from DESC, recorded_at DESC)",
    """CREATE TABLE IF NOT EXISTS refunds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        refund_id TEXT NOT NULL UNIQUE,
        order_id TEXT NOT NULL,
        event_id TEXT,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'APPLIED',
        currency TEXT,
        goods_refund TEXT NOT NULL DEFAULT '0',
        delivery_refund TEXT NOT NULL DEFAULT '0',
        total_refund TEXT NOT NULL DEFAULT '0',
        goods_reversed TEXT NOT NULL DEFAULT '0',
        delivery_reversed TEXT NOT NULL DEFAULT '0',
        base_reversed TEXT NOT NULL DEFAULT '0',
        merchant_delta TEXT NOT NULL DEFAULT '0',
        platform_delta TEXT NOT NULL DEFAULT '0',
        agent_delta TEXT NOT NULL DEFAULT '0',
        rider_delta TEXT NOT NULL DEFAULT '0',
        tax_delta TEXT NOT NULL DEFAULT '0',
        customer_cash_delta TEXT NOT NULL DEFAULT '0',
        components_json TEXT,
        line_refunds_json TEXT,
        tax_by_category_json TEXT,
        refunded_at TEXT,
        recorded_at TEXT,
        applied_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds (order_id, status, id)",
    """CREATE TABLE IF NOT EXISTS delivery_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        adjustment_id TEXT NOT NULL UNIQUE,
        order_id TEXT NOT NULL,
        extra_rider_payout TEXT NOT NULL DEFAULT '0',
        platform_delta TEXT NOT NULL DEFAULT '0',
        agent_delta TEXT NOT NULL DEFAULT '0',
        rider_delta TEXT NOT NULL DEFAULT '0',
        platform_share_ratio TEXT,
        agent_share_ratio TEXT,
        reason TEXT,
        currency TEXT,
        occurred_at TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_adjustments_order ON delivery_adjustments (order_id, id)",
    """CREATE TABLE IF NOT EXISTS disputes (
        dispute_id TEXT PRIMARY KEY,
        order_id TEXT,
        merchant_id TEXT NOT NULL,
        currency TEXT,
        status TEXT NOT NULL DEFAULT 'OPEN',
        verdict TEXT,
        freeze_amount TEXT NOT NULL DEFAULT '0',
        frozen_amount TEXT NOT NULL DEFAULT '0',
        penalty_total TEXT NOT NULL DEFAULT '0',
        merchant_penalty_ratio TEXT,
        reason TEXT,
        opened_at TEXT,
        recorded_at TEXT,
        resolved_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes (merchant_id, status)",
    """CREATE TABLE IF NOT EXISTS value_added_charges (
        charge_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        country TEXT,
        currency TEXT,
        service_type TEXT,
        amount_ex_tax TEXT NOT NULL DEFAULT '0',
        tax_rate TEXT,
        tax_amount TEXT NOT NULL DEFAULT '0',
        total_charged TEXT NOT NULL DEFAULT '0',
        debt_incurred TEXT NOT NULL DEFAULT '0',
        occurred_at TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_vas_merchant ON value_added_charges (merchant_id, occurred_at)",
    """CREATE TABLE IF NOT EXISTS clawbacks (
        clawback_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        currency TEXT,
        recovered_amount TEXT NOT NULL DEFAULT '0',
        remaining_debt TEXT NOT NULL DEFAULT '0',
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id TEXT PRIMARY KEY,
        country TEXT,
        period TEXT,
        settled_at TEXT,
        recorded_at TEXT,
        adjusted_merchants_count INTEGER NOT NULL DEFAULT 0,
        adjustments_json TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS bracket_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        settlement_id TEXT NOT NULL,
        merchant_id TEXT NOT NULL,
        period TEXT NOT NULL,
        currency TEXT NOT NULL,
        delta_merchant TEXT NOT NULL DEFAULT '0',
        delta_platform TEXT NOT NULL DEFAULT '0',
        delta_agent TEXT NOT NULL DEFAULT '0',
        entry_id TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_bracket_adj ON bracket_adjustments (merchant_id, period, currency)",
]

_V3 = [
    """CREATE TABLE IF NOT EXISTS fx_rates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        base_currency TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        rate TEXT NOT NULL,
        spread_bps INTEGER NOT NULL DEFAULT 0,
        effective_date TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        UNIQUE (base_currency, quote_currency, effective_date)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_fx ON fx_rates (base_currency, quote_currency, effective_date DESC)",
    """CREATE TABLE IF NOT EXISTS store_transfers (
        transfer_id TEXT PRIMARY KEY,
        store_id TEXT NOT NULL,
        old_merchant_id TEXT,
        new_merchant_id TEXT NOT NULL,
        transfer_mode TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_transfers ON store_transfers (store_id, effective_from DESC)",
    """CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id TEXT PRIMARY KEY,
        entity_id TEXT NOT NULL,
        amount TEXT NOT NULL,
        currency TEXT NOT NULL,
        payout_currency TEXT NOT NULL,
        payout_amount TEXT NOT NULL,
        fx_rate TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        requested_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        reconciled_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_withdrawals ON withdrawals (entity_id, payout_currency, status, requested_at)",
    """CREATE TABLE IF NOT EXISTS bank_statements (
        bank_txn_id TEXT PRIMARY KEY,
        batch_id TEXT,
        entity_id TEXT,
        currency TEXT,
        paid_amount TEXT NOT NULL DEFAULT '0',
        bank_fee TEXT NOT NULL DEFAULT '0',
        status TEXT NOT NULL DEFAULT 'UNMATCHED',
        matched_withdrawal_ids TEXT,
        withdrawal_ids TEXT,
        paid_at TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_bank_statements ON bank_statements (entity_id, currency, status)",
    """CREATE TABLE IF NOT EXISTS bank_returns (
        return_id TEXT PRIMARY KEY,
        withdrawal_id TEXT NOT NULL,
        return_fee TEXT NOT NULL DEFAULT '0',
        reason TEXT,
        returned_at TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS period_closures (
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        closed_at TEXT,
        recorded_at TEXT,
        entry_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (country, period)
    )""",
    """CREATE TABLE IF NOT EXISTS rebate_recalcs (
        recalc_id TEXT PRIMARY KEY,
        country TEXT,
        year INTEGER,
        resolved_period TEXT,
        recalculated_at TEXT,
        recorded_at TEXT,
        adjustments_json TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rebate_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recalc_id TEXT NOT NULL,
        merchant_id TEXT NOT NULL,
        year INTEGER NOT NULL,
        currency TEXT NOT NULL,
        delta_merchant TEXT NOT NULL DEFAULT '0',
        delta_platform TEXT NOT NULL DEFAULT '0',
        delta_agent TEXT NOT NULL DEFAULT '0',
        commission_platform TEXT NOT NULL DEFAULT '0',
        commission_agent TEXT NOT NULL DEFAULT '0',
        rebate TEXT NOT NULL DEFAULT '0',
        entry_id TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_rebate_adj ON rebate_adjustments (merchant_id, year, currency)",
]

# 第 2/3 轮新增列统一登记在这里：启动时探测缺失即补列，绝不重建表。
_COLUMN_PATCHES: list[tuple[str, str, str]] = [
    ("orders", "contract_id", "TEXT"),
    ("orders", "rider_tier", "TEXT"),
    ("ledger_entries", "ref_id", "TEXT"),
    ("ledger_entries", "country", "TEXT"),
    ("bracket_adjustments", "kind", "TEXT"),
]

MIGRATIONS: list[tuple[int, list[str]]] = [(1, _V1), (2, _V2), (3, _V3)]


def _table_columns(conn, table: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"] for row in rows}


def ensure_columns(conn, patches: list[tuple[str, str, str]] | None = None) -> None:
    for table, column, ddl in (patches if patches is not None else _COLUMN_PATCHES):
        if column in _table_columns(conn, table):
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def migrate(conn) -> None:
    """把库升级到最新版本；已升级的库只做一次空转探测。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
    current = int(row["value"]) if row and str(row["value"]).isdigit() else 0
    for version, statements in MIGRATIONS:
        if version <= current:
            continue
        for sql in statements:
            conn.execute(sql)
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (str(version),),
        )
        current = version
    ensure_columns(conn)
