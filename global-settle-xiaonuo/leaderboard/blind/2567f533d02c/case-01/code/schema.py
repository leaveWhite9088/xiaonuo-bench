# -*- coding: utf-8 -*-
"""幂等建表与在线平滑数据库迁移模块（Round 1 → Round 2 → Round 3，严禁 DROP TABLE）。"""
from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 3


def table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def existing_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return {r[1] for r in rows}


def ensure_column(conn: sqlite3.Connection, table_name: str, column_name: str, col_ddl: str) -> None:
    """仅当列不存在时在线执行 ALTER TABLE ADD COLUMN。"""
    if table_exists(conn, table_name) and column_name not in existing_columns(conn, table_name):
        conn.execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{column_name}" {col_ddl}')


def init_schema(db_manager) -> None:
    """初始化或在线平滑升级数据库结构（支持 R1/R2 老库无损升至 R3）。"""
    with db_manager._init_lock:
        with db_manager.transaction(immediate=True) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )

            # -------------------- Round 1 基础表 --------------------
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS org_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    change_id TEXT UNIQUE NOT NULL,
                    node_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    parent_id TEXT,
                    country TEXT,
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_org_history_node_eff ON org_history(node_id, effective_from_key, recorded_at_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_org_history_parent ON org_history(parent_id, node_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_org_history_rec ON org_history(recorded_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS store_status_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    store_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_store_status_lookup ON store_status_history(store_id, effective_from_key, recorded_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rider_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    rider_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    country TEXT,
                    tier TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    UNIQUE(rider_id, effective_from_key, recorded_at_key, tier, agent_id)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_history_lookup ON rider_history(rider_id, effective_from_key, recorded_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rules (
                    rule_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    settlement_currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    effective_to TEXT,
                    effective_to_key TEXT,
                    published_at TEXT NOT NULL,
                    published_at_key TEXT NOT NULL,
                    tax_mode TEXT NOT NULL,
                    default_tax_rate TEXT NOT NULL,
                    category_tax_rates_json TEXT NOT NULL,
                    settlement_delay_days INTEGER NOT NULL,
                    commission_tiers_json TEXT NOT NULL,
                    annual_rebate_tiers_json TEXT NOT NULL,
                    ext_config_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_lookup ON rules(country, published_at_key, effective_from_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_currency ON rules(settlement_currency)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    order_id TEXT,
                    response_json TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_order_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    order_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    event_time_key TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_events_order ON pending_order_events(order_id, event_time_key, recorded_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    create_event_id TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    country TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    merchant_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    rider_id TEXT,
                    order_currency TEXT NOT NULL,
                    settlement_currency TEXT,
                    currency_decimals INTEGER,
                    fx_rate TEXT,
                    tax_charged TEXT,
                    lines_json TEXT NOT NULL,
                    coupons_json TEXT NOT NULL DEFAULT '[]',
                    delivery_pricing_json TEXT NOT NULL,
                    customer_paid TEXT NOT NULL,
                    ordered_at TEXT NOT NULL,
                    ordered_at_key TEXT NOT NULL,
                    create_recorded_at TEXT NOT NULL,
                    create_recorded_at_key TEXT NOT NULL,
                    status TEXT NOT NULL,
                    funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
                    rule_id_used TEXT,
                    settled_at TEXT,
                    settled_at_key TEXT,
                    settled_recorded_at TEXT,
                    settled_recorded_at_key TEXT,
                    release_eligible_at TEXT,
                    release_eligible_at_key TEXT,
                    goods_net_for_gmv TEXT NOT NULL DEFAULT '0',
                    tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
                    net_splits_json TEXT NOT NULL DEFAULT '{}',
                    period TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id, period, status)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, status, release_eligible_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger_entries (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT UNIQUE NOT NULL,
                    order_id TEXT NOT NULL,
                    entry_type TEXT NOT NULL,
                    period TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    merchant_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    rider_id TEXT,
                    merchant_delta TEXT NOT NULL,
                    platform_delta TEXT NOT NULL,
                    agent_delta TEXT NOT NULL,
                    rider_delta TEXT NOT NULL,
                    tax_delta TEXT NOT NULL,
                    customer_cash_delta TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    occurred_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    explanation TEXT NOT NULL,
                    affects_pending INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, recorded_at_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_merchant_ccy ON ledger_entries(currency, merchant_id, recorded_at_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_agent_ccy ON ledger_entries(currency, agent_id, recorded_at_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_rider_ccy ON ledger_entries(currency, rider_id, recorded_at_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_period ON ledger_entries(period, currency)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_ccy_rec ON ledger_entries(currency, recorded_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settlement_releases (
                    release_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    release_until TEXT NOT NULL,
                    release_until_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    released_orders_count INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS settlement_release_items (
                    release_id TEXT NOT NULL,
                    order_id TEXT PRIMARY KEY,
                    released_at TEXT NOT NULL,
                    released_at_key TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_release_items_rec ON settlement_release_items(recorded_at_key)")

            # -------------------- Round 2 在线增列 --------------------
            for col, ddl in [
                ("contract_id_used", "TEXT"),
                ("settlement_delay_days", "INTEGER"),
                ("coupon_breakdown_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("applied_coupons_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("full_splits_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("commission_base_amount", "TEXT NOT NULL DEFAULT '0'"),
                ("platform_commission_original", "TEXT NOT NULL DEFAULT '0'"),
                ("agent_commission_original", "TEXT NOT NULL DEFAULT '0'"),
                ("delivery_fee_original", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_goods_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_delivery_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_tax_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_customer_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_plat_comm_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_agent_comm_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_plat_cpn_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_agent_cpn_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_rider_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_deliv_sub_total", "TEXT NOT NULL DEFAULT '0'"),
                ("refunded_comm_base_total", "TEXT NOT NULL DEFAULT '0'"),
                ("line_refunded_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("cat_tax_refunded_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("tax_mode_used", "TEXT"),
                # Round 3
                ("liability_merchant_id", "TEXT"),
                ("liability_agent_id", "TEXT"),
            ]:
                ensure_column(conn, "orders", col, ddl)

            for col, ddl in [
                ("store_id", "TEXT"),
                ("category_tax_delta_json", "TEXT NOT NULL DEFAULT '{}'"),
                ("commission_base_delta", "TEXT NOT NULL DEFAULT '0'"),
                ("platform_comm_delta", "TEXT NOT NULL DEFAULT '0'"),
                ("agent_comm_delta", "TEXT NOT NULL DEFAULT '0'"),
                ("origin_period", "TEXT"),
                # Round 3
                ("country", "TEXT"),
            ]:
                ensure_column(conn, "ledger_entries", col, ddl)

            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_country_period ON ledger_entries(country, period)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_origin_period ON ledger_entries(merchant_id, currency, origin_period)")

            # -------------------- Round 2 新增业务表 --------------------
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS campaigns (
                    campaign_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    budget_cap TEXT NOT NULL,
                    platform_ratio TEXT NOT NULL,
                    agent_ratio TEXT NOT NULL,
                    merchant_ratio TEXT NOT NULL,
                    min_order_amount TEXT NOT NULL DEFAULT '0',
                    allowed_categories_json TEXT,
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    effective_to TEXT,
                    effective_to_key TEXT,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    budget_used TEXT NOT NULL DEFAULT '0',
                    orders_count INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS campaign_usages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    coupon_id TEXT,
                    subsidy_amount TEXT NOT NULL,
                    order_delta INTEGER NOT NULL DEFAULT 0,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usages ON campaign_usages(campaign_id, recorded_at_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usages_order ON campaign_usages(order_id)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS coupons (
                    coupon_id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    discount_amount TEXT NOT NULL,
                    user_id TEXT,
                    status TEXT NOT NULL DEFAULT 'ISSUED',
                    used_order_id TEXT,
                    expires_at TEXT,
                    expires_at_key TEXT,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS contract_overrides (
                    contract_id TEXT PRIMARY KEY,
                    target_id TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    commission_tiers_json TEXT,
                    settlement_delay_days INTEGER,
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    effective_to TEXT,
                    effective_to_key TEXT,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, recorded_at_key, effective_from_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS refunds (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    refund_id TEXT UNIQUE NOT NULL,
                    event_id TEXT,
                    order_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    line_refunds_json TEXT NOT NULL DEFAULT '[]',
                    refund_items_amount TEXT,
                    refund_delivery_amount TEXT NOT NULL DEFAULT '0',
                    refund_tax_amount TEXT,
                    total_refund_to_customer TEXT NOT NULL,
                    fx_rate TEXT,
                    status TEXT NOT NULL,
                    splits_json TEXT NOT NULL DEFAULT '{}',
                    refunded_at TEXT NOT NULL,
                    refunded_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, recorded_at_key)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS delivery_adjustments (
                    adjustment_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    extra_rider_payout TEXT NOT NULL,
                    platform_share_ratio TEXT NOT NULL,
                    agent_share_ratio TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL,
                    occurred_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS disputes (
                    dispute_id TEXT PRIMARY KEY,
                    order_id TEXT,
                    merchant_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    initial_freeze_amount TEXT NOT NULL,
                    frozen_amount TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verdict TEXT,
                    penalty_total TEXT NOT NULL DEFAULT '0',
                    merchant_penalty_ratio TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    opened_at TEXT NOT NULL,
                    opened_at_key TEXT NOT NULL,
                    open_recorded_at TEXT NOT NULL,
                    open_recorded_at_key TEXT NOT NULL,
                    resolved_at TEXT,
                    resolved_at_key TEXT,
                    resolve_recorded_at TEXT,
                    resolve_recorded_at_key TEXT
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, status)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS value_added_charges (
                    charge_id TEXT PRIMARY KEY,
                    merchant_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    country TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    service_type TEXT NOT NULL,
                    amount_ex_tax TEXT NOT NULL,
                    tax_rate TEXT NOT NULL,
                    tax_amount TEXT NOT NULL,
                    total_charged TEXT NOT NULL,
                    debt_incurred TEXT NOT NULL DEFAULT '0',
                    period TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    occurred_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON value_added_charges(merchant_id, period, currency)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS debt_clawbacks (
                    clawback_id TEXT PRIMARY KEY,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    recovered_amount TEXT NOT NULL,
                    remaining_debt TEXT NOT NULL,
                    released_orders_count INTEGER NOT NULL DEFAULT 0,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bracket_settlements (
                    settlement_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )

            # -------------------- Round 3 新增全球资金与封账表 --------------------
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fx_rates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    base_currency TEXT NOT NULL,
                    quote_currency TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    spread_bps INTEGER NOT NULL DEFAULT 0,
                    effective_date TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fx_lookup ON fx_rates(base_currency, quote_currency, effective_date, recorded_at_key)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS store_transfers (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transfer_id TEXT UNIQUE NOT NULL,
                    store_id TEXT NOT NULL,
                    old_merchant_id TEXT NOT NULL,
                    old_agent_id TEXT NOT NULL,
                    new_merchant_id TEXT NOT NULL,
                    new_agent_id TEXT NOT NULL,
                    transfer_mode TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_from_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from_key, recorded_at_key)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS store_transfer_pending_orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transfer_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    new_merchant_id TEXT NOT NULL,
                    new_agent_id TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_trf_pending_order ON store_transfer_pending_orders(order_id, recorded_at_key)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS withdrawals (
                    withdrawal_id TEXT PRIMARY KEY,
                    entity_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL DEFAULT 'MERCHANT',
                    country TEXT NOT NULL DEFAULT '',
                    currency TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    payout_currency TEXT NOT NULL,
                    payout_amount TEXT NOT NULL,
                    fx_rate_used TEXT NOT NULL,
                    status TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    requested_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    reconciled_at_key TEXT,
                    returned_at_key TEXT
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, currency, status)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_withdrawals_payout ON withdrawals(entity_id, payout_currency, status, requested_at_key)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bank_statement_batches (
                    batch_id TEXT PRIMARY KEY,
                    atomic INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bank_statements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    bank_txn_id TEXT UNIQUE NOT NULL,
                    batch_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    paid_amount TEXT NOT NULL,
                    bank_fee TEXT NOT NULL,
                    paid_at TEXT NOT NULL,
                    paid_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL,
                    requested_withdrawal_ids_json TEXT,
                    matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_bank_stmt_unmatched ON bank_statements(status, entity_id, currency, paid_at_key)"
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bank_returns (
                    return_id TEXT PRIMARY KEY,
                    withdrawal_id TEXT NOT NULL,
                    return_fee TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    returned_at TEXT NOT NULL,
                    returned_at_key TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_at_key TEXT NOT NULL
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS closed_periods (
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    closed_at_key TEXT NOT NULL,
                    entry_count INTEGER NOT NULL,
                    PRIMARY KEY (country, period)
                )
                """
            )

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rebate_recalculations (
                    recalc_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    recalculated_at TEXT NOT NULL,
                    resolved_period TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )

            # 无损回填 R1/R2 历史分录的国家字段（仅补充 NULL，不改动任何金额）
            conn.execute(
                """
                UPDATE ledger_entries
                SET country = (SELECT o.country FROM orders o WHERE o.order_id = ledger_entries.order_id)
                WHERE country IS NULL
                  AND EXISTS (SELECT 1 FROM orders o WHERE o.order_id = ledger_entries.order_id)
                """
            )
            conn.execute(
                """
                UPDATE ledger_entries
                SET country = (SELECT v.country FROM value_added_charges v WHERE v.charge_id = ledger_entries.order_id)
                WHERE country IS NULL
                  AND entry_type = 'VALUE_ADDED_FEE'
                  AND EXISTS (SELECT 1 FROM value_added_charges v WHERE v.charge_id = ledger_entries.order_id)
                """
            )
            conn.execute(
                """
                UPDATE ledger_entries
                SET country = (SELECT r.country FROM rules r WHERE r.settlement_currency = ledger_entries.currency ORDER BY r.rowid ASC LIMIT 1)
                WHERE country IS NULL
                """
            )

            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
