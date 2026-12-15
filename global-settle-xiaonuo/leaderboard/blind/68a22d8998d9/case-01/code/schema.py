# -*- coding: utf-8 -*-
"""SQLite 幂等建表与在线增量迁移（Round 1 → Round 2 平滑演进）。

所有 DDL 均采用 CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS，
新增业务字段统一通过 ensure_column() 走 ALTER TABLE ADD COLUMN（仅当列缺失），
绝不 DROP 老表或清空已有业务数据。
"""
from __future__ import annotations

from db import DatabaseManager


DDL_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS org_changes (
        change_id TEXT PRIMARY KEY,
        node_id TEXT NOT NULL,
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS org_nodes (
        node_id TEXT PRIMARY KEY,
        node_type TEXT NOT NULL,
        parent_id TEXT,
        country TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS org_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        change_id TEXT,
        node_id TEXT NOT NULL,
        node_type TEXT NOT NULL,
        parent_id TEXT,
        country TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_org_versions_node ON org_versions(node_id, effective_from)",
    "CREATE INDEX IF NOT EXISTS idx_org_nodes_parent ON org_nodes(parent_id)",
    """
    CREATE TABLE IF NOT EXISTS store_status_events (
        event_id TEXT PRIMARY KEY,
        store_id TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id, effective_from)",
    """
    CREATE TABLE IF NOT EXISTS rider_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rider_id TEXT NOT NULL,
        agent_id TEXT,
        country TEXT,
        tier TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rider_versions ON rider_versions(rider_id, effective_from)",
    """
    CREATE TABLE IF NOT EXISTS riders (
        rider_id TEXT PRIMARY KEY,
        agent_id TEXT,
        country TEXT,
        tier TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rules (
        rule_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        settlement_currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        published_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        tax_mode TEXT NOT NULL,
        default_tax_rate TEXT NOT NULL,
        category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
        settlement_delay_days INTEGER NOT NULL DEFAULT 0,
        commission_tiers_json TEXT NOT NULL DEFAULT '[]',
        annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
        ext_config_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from)",
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        event_id TEXT,
        channel TEXT,
        country TEXT NOT NULL,
        store_id TEXT NOT NULL,
        merchant_id TEXT,
        agent_id TEXT,
        rider_id TEXT,
        period TEXT,
        order_currency TEXT,
        settlement_currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL,
        fx_rate TEXT,
        rule_id TEXT,
        contract_id TEXT,
        commission_tiers_json TEXT,
        status TEXT NOT NULL,
        funds_stage TEXT NOT NULL DEFAULT 'NONE',
        order_json TEXT NOT NULL,
        financial_json TEXT,
        splits_json TEXT,
        initial_splits_json TEXT,
        tax_breakdown_json TEXT,
        tax_breakdown_initial_json TEXT,
        attribution_json TEXT,
        gross_goods_amount TEXT,
        effective_gross_goods TEXT,
        discount_total TEXT,
        merchant_discount_total TEXT,
        platform_discount_total TEXT,
        agent_discount_total TEXT,
        net_goods_amount TEXT,
        tax_amount TEXT,
        commission_platform_current TEXT NOT NULL DEFAULT '0',
        commission_agent_current TEXT NOT NULL DEFAULT '0',
        refunded_items_gross TEXT NOT NULL DEFAULT '0',
        refunded_delivery TEXT NOT NULL DEFAULT '0',
        refunded_tax TEXT NOT NULL DEFAULT '0',
        refunded_total TEXT NOT NULL DEFAULT '0',
        refunded_goods_net TEXT NOT NULL DEFAULT '0',
        refunded_commission_platform TEXT NOT NULL DEFAULT '0',
        refunded_commission_agent TEXT NOT NULL DEFAULT '0',
        refunded_rider_net TEXT NOT NULL DEFAULT '0',
        refunded_lines_json TEXT NOT NULL DEFAULT '{}',
        refunded_line_detail_json TEXT NOT NULL DEFAULT '{}',
        ordered_at TEXT,
        recorded_at TEXT,
        completed_at TEXT,
        cancelled_at TEXT,
        completed_recorded_at TEXT,
        cancelled_recorded_at TEXT,
        business_at TEXT,
        settlement_delay_days INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, country, funds_stage)",
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant_month ON orders(merchant_id, status, period, settlement_currency)",
    """
    CREATE TABLE IF NOT EXISTS order_events (
        event_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        response_status INTEGER NOT NULL,
        response_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events(order_id)",
    """
    CREATE TABLE IF NOT EXISTS pending_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        order_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        received_at TEXT NOT NULL,
        processed INTEGER NOT NULL DEFAULT 0,
        response_status INTEGER,
        response_json TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pending_order ON pending_events(order_id, processed, id)",
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        store_id TEXT,
        country TEXT,
        source_type TEXT,
        source_id TEXT,
        entry_type TEXT NOT NULL,
        period TEXT,
        currency TEXT NOT NULL,
        merchant_id TEXT,
        agent_id TEXT,
        rider_id TEXT,
        merchant_delta TEXT NOT NULL,
        platform_delta TEXT NOT NULL,
        agent_delta TEXT NOT NULL,
        rider_delta TEXT NOT NULL,
        tax_delta TEXT NOT NULL,
        customer_cash_delta TEXT NOT NULL,
        occurred_at TEXT,
        recorded_at TEXT,
        explanation TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, period, currency)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, period, currency)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_recorded ON ledger_entries(recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS accounts (
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        pending_balance TEXT NOT NULL DEFAULT '0',
        settled_balance TEXT NOT NULL DEFAULT '0',
        frozen_balance TEXT NOT NULL DEFAULT '0',
        debt_balance TEXT NOT NULL DEFAULT '0',
        withdrawn_total TEXT NOT NULL DEFAULT '0',
        pending_withdrawal TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY (entity_id, currency)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS account_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        event_type TEXT NOT NULL,
        pending_delta TEXT NOT NULL DEFAULT '0',
        settled_delta TEXT NOT NULL DEFAULT '0',
        frozen_delta TEXT NOT NULL DEFAULT '0',
        debt_delta TEXT NOT NULL DEFAULT '0',
        withdrawn_delta TEXT NOT NULL DEFAULT '0',
        pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
        order_id TEXT,
        release_id TEXT,
        occurred_at TEXT,
        recorded_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_account_events ON account_events(entity_id, currency, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_account_events_order ON account_events(order_id)",
    """
    CREATE TABLE IF NOT EXISTS releases (
        release_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        release_until TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        released_orders_count INTEGER NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    # -------------------- Round 2 新增表 --------------------
    """
    CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        budget_cap TEXT NOT NULL,
        budget_used TEXT NOT NULL DEFAULT '0',
        orders_count INTEGER NOT NULL DEFAULT 0,
        platform_ratio TEXT NOT NULL,
        agent_ratio TEXT NOT NULL,
        merchant_ratio TEXT NOT NULL,
        min_order_amount TEXT NOT NULL DEFAULT '0',
        allowed_categories_json TEXT NOT NULL DEFAULT '[]',
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        recorded_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS campaign_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id TEXT NOT NULL,
        order_id TEXT,
        event_type TEXT NOT NULL,
        delta_budget TEXT NOT NULL,
        delta_orders INTEGER NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_campaign_events ON campaign_events(campaign_id, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS coupons (
        coupon_id TEXT PRIMARY KEY,
        campaign_id TEXT,
        discount_amount TEXT NOT NULL,
        user_id TEXT,
        expires_at TEXT,
        status TEXT NOT NULL DEFAULT 'ISSUED',
        used_order_id TEXT,
        recorded_at TEXT NOT NULL,
        used_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_campaign_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        campaign_id TEXT NOT NULL,
        coupon_ids_json TEXT NOT NULL DEFAULT '[]',
        discount_total TEXT NOT NULL,
        subsidy_amount TEXT NOT NULL,
        platform_share TEXT NOT NULL,
        agent_share TEXT NOT NULL,
        merchant_share TEXT NOT NULL,
        reversed INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        currency TEXT NOT NULL,
        decimals INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_usage_order ON order_campaign_usage(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_usage_campaign ON order_campaign_usage(campaign_id)",
    """
    CREATE TABLE IF NOT EXISTS contracts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        contract_id TEXT NOT NULL,
        target_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        commission_tiers_json TEXT,
        settlement_delay_days INTEGER,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_type, target_id, effective_from)",
    "CREATE INDEX IF NOT EXISTS idx_contracts_id ON contracts(contract_id)",
    """
    CREATE TABLE IF NOT EXISTS refunds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        refund_id TEXT NOT NULL,
        event_id TEXT NOT NULL,
        order_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        total_refund_to_customer TEXT NOT NULL,
        status TEXT NOT NULL,
        refunded_at TEXT,
        recorded_at TEXT,
        line_refunds_json TEXT,
        deltas_json TEXT,
        tax_breakdown_delta_json TEXT,
        period TEXT,
        currency TEXT,
        decimals INTEGER,
        response_json TEXT NOT NULL,
        UNIQUE(event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, status)",
    """
    CREATE TABLE IF NOT EXISTS pending_refunds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        refund_id TEXT,
        order_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        received_at TEXT NOT NULL,
        processed INTEGER NOT NULL DEFAULT 0,
        response_status INTEGER,
        response_json TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pending_refunds ON pending_refunds(order_id, processed, id)",
    """
    CREATE TABLE IF NOT EXISTS order_pending (
        order_id TEXT NOT NULL,
        role TEXT NOT NULL,
        entity_id TEXT,
        currency TEXT NOT NULL,
        decimals INTEGER NOT NULL,
        amount TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY (order_id, role)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS delivery_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        adjustment_id TEXT NOT NULL UNIQUE,
        order_id TEXT NOT NULL,
        extra_rider_payout TEXT NOT NULL,
        platform_share TEXT NOT NULL,
        agent_share TEXT NOT NULL,
        reason TEXT,
        occurred_at TEXT,
        recorded_at TEXT,
        response_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS disputes (
        dispute_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        merchant_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        reason TEXT,
        status TEXT NOT NULL,
        verdict TEXT,
        original_frozen TEXT NOT NULL,
        frozen_remaining TEXT NOT NULL,
        penalty_total TEXT NOT NULL DEFAULT '0',
        opened_at TEXT,
        opened_recorded_at TEXT,
        resolved_at TEXT,
        resolved_recorded_at TEXT,
        resolve_event_id TEXT,
        resolve_response_json TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_disputes_order ON disputes(order_id)",
    """
    CREATE TABLE IF NOT EXISTS value_added_charges (
        charge_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        country TEXT,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        service_type TEXT,
        amount_ex_tax TEXT NOT NULL,
        tax_rate TEXT NOT NULL,
        tax_amount TEXT NOT NULL,
        total_charged TEXT NOT NULL,
        debt_incurred TEXT NOT NULL DEFAULT '0',
        occurred_at TEXT,
        recorded_at TEXT,
        response_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vas_merchant ON value_added_charges(merchant_id, currency, occurred_at)",
    """
    CREATE TABLE IF NOT EXISTS debt_clawbacks (
        clawback_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        settled_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bracket_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        settlement_id TEXT NOT NULL,
        merchant_id TEXT NOT NULL,
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        currency TEXT NOT NULL,
        delta_merchant TEXT NOT NULL,
        delta_platform TEXT NOT NULL,
        delta_agent TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_bracket_adj ON bracket_adjustments(merchant_id, period, country, currency)",
    # -------------------- Round 3 新增表 --------------------
    """
    CREATE TABLE IF NOT EXISTS fx_rates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        base_currency TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        rate TEXT NOT NULL,
        spread_bps INTEGER NOT NULL DEFAULT 0,
        effective_date TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fx_pair ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS store_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        transfer_id TEXT NOT NULL UNIQUE,
        store_id TEXT NOT NULL,
        old_merchant_id TEXT,
        new_merchant_id TEXT NOT NULL,
        transfer_mode TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_transfers_store ON store_transfers(store_id, effective_from)",
    """
    CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id TEXT PRIMARY KEY,
        entity_id TEXT NOT NULL,
        country TEXT,
        amount TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        payout_currency TEXT NOT NULL,
        payout_decimals INTEGER NOT NULL DEFAULT 2,
        payout_amount TEXT NOT NULL,
        fx_rate_used TEXT,
        status TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        reconciled_at TEXT,
        returned_at TEXT,
        response_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, payout_currency, status, requested_at)",
    """
    CREATE TABLE IF NOT EXISTS bank_batches (
        batch_id TEXT PRIMARY KEY,
        atomic INTEGER NOT NULL,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_statements (
        bank_txn_id TEXT PRIMARY KEY,
        batch_id TEXT,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        paid_amount TEXT NOT NULL,
        bank_fee TEXT NOT NULL DEFAULT '0',
        paid_at TEXT,
        withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
        matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_bank_stmt_match ON bank_statements(entity_id, currency, status, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS bank_returns (
        return_id TEXT PRIMARY KEY,
        withdrawal_id TEXT NOT NULL,
        return_fee TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        reason TEXT,
        returned_at TEXT,
        recorded_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS closed_periods (
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        closed_at TEXT NOT NULL,
        entry_count INTEGER NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (country, period)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rebate_recalculations (
        recalc_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        year INTEGER NOT NULL,
        resolved_period TEXT NOT NULL,
        recalculated_at TEXT NOT NULL,
        response_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rebate_adjustments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recalc_id TEXT NOT NULL,
        merchant_id TEXT NOT NULL,
        country TEXT NOT NULL,
        year INTEGER NOT NULL,
        period TEXT NOT NULL,
        currency TEXT NOT NULL,
        delta_merchant TEXT NOT NULL,
        delta_platform TEXT NOT NULL,
        delta_agent TEXT NOT NULL,
        commission_delta_platform TEXT NOT NULL DEFAULT '0',
        commission_delta_agent TEXT NOT NULL DEFAULT '0',
        rebate_amount TEXT NOT NULL DEFAULT '0',
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rebate_adj ON rebate_adjustments(merchant_id, country, year, currency)",
]


def table_columns(conn, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {r["name"] for r in rows}


def ensure_column(conn, table: str, column: str, ddl_type: str) -> None:
    """在线增量迁表：仅当列不存在时 ALTER TABLE ADD COLUMN（保留全部老数据）。"""
    if column not in table_columns(conn, table):
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {ddl_type}')


ORDER_EXTRA_COLUMNS = [
    ("merchant_id", "TEXT"),
    ("agent_id", "TEXT"),
    ("period", "TEXT"),
    ("contract_id", "TEXT"),
    ("commission_tiers_json", "TEXT"),
    ("financial_json", "TEXT"),
    ("initial_splits_json", "TEXT"),
    ("tax_breakdown_initial_json", "TEXT"),
    ("gross_goods_amount", "TEXT"),
    ("effective_gross_goods", "TEXT"),
    ("discount_total", "TEXT"),
    ("merchant_discount_total", "TEXT"),
    ("platform_discount_total", "TEXT"),
    ("agent_discount_total", "TEXT"),
    ("commission_platform_current", "TEXT NOT NULL DEFAULT '0'"),
    ("commission_agent_current", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_items_gross", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_delivery", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_tax", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_goods_net", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_commission_platform", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_commission_agent", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_rider_net", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_lines_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("refunded_line_detail_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("completed_recorded_at", "TEXT"),
    ("cancelled_recorded_at", "TEXT"),
]

LEDGER_EXTRA_COLUMNS = [
    ("store_id", "TEXT"),
    ("source_type", "TEXT"),
    ("source_id", "TEXT"),
    ("country", "TEXT"),
]


def migrate_schema(conn) -> None:
    """Round 1 → Round 2 幂等在线迁移：只加列/加表，不删老数据。"""
    for col, ddl in ORDER_EXTRA_COLUMNS:
        ensure_column(conn, "orders", col, ddl)
    for col, ddl in LEDGER_EXTRA_COLUMNS:
        ensure_column(conn, "ledger_entries", col, ddl)
    # 新增索引（需在列补齐后创建）
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_merchant_month2 "
        "ON orders(merchant_id, status, period, settlement_currency)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_store ON ledger_entries(store_id, period, currency)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_source ON ledger_entries(source_type, source_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_country_period "
        "ON ledger_entries(country, period)"
    )
    # 回填历史总账分录的 country 字段（Round1/2 老数据在线升级）
    conn.execute(
        "UPDATE ledger_entries SET country=(SELECT country FROM orders "
        "WHERE orders.order_id=ledger_entries.order_id) "
        "WHERE (country IS NULL OR country='') AND order_id<>''"
    )
    conn.execute(
        "UPDATE ledger_entries SET country=(SELECT COALESCE(country,'') FROM value_added_charges "
        "WHERE value_added_charges.charge_id=ledger_entries.source_id) "
        "WHERE (country IS NULL OR country='') AND source_type='VALUE_ADDED'"
    )
    conn.execute(
        "UPDATE ledger_entries SET country=(SELECT country FROM bracket_adjustments "
        "WHERE bracket_adjustments.settlement_id=ledger_entries.source_id LIMIT 1) "
        "WHERE (country IS NULL OR country='') AND source_type='BRACKET'"
    )


def init_schema(db_manager: DatabaseManager) -> None:
    with db_manager.transaction() as conn:
        for stmt in DDL_STATEMENTS:
            conn.execute(stmt)
        migrate_schema(conn)
