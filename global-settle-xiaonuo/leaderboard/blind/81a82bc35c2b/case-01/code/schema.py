# -*- coding: utf-8 -*-
"""Idempotent SQLite schema management and non-destructive online migrations (Round 1 + Round 2)."""
from __future__ import annotations

from db import DatabaseManager


def get_table_columns(conn, table_name: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return {row[1] for row in rows}


def ensure_columns(conn, table_name: str, columns: dict[str, str]) -> None:
    existing = get_table_columns(conn, table_name)
    for col, col_def in columns.items():
        if col not in existing:
            conn.execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{col}" {col_def}')


def init_schema(db: DatabaseManager) -> None:
    with db._init_lock:
        conn = db.connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS org_changes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    change_id TEXT UNIQUE NOT NULL,
                    node_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    parent_id TEXT,
                    country TEXT,
                    effective_from TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_org_changes_node
                    ON org_changes(node_id, effective_from DESC, recorded_at DESC, seq DESC);
                CREATE INDEX IF NOT EXISTS idx_org_changes_parent
                    ON org_changes(parent_id);

                CREATE TABLE IF NOT EXISTS store_status_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT UNIQUE NOT NULL,
                    store_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    effective_from TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_store_status_store
                    ON store_status_events(store_id, effective_from DESC, recorded_at DESC, seq DESC);

                CREATE TABLE IF NOT EXISTS rider_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    rider_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    country TEXT,
                    tier TEXT NOT NULL DEFAULT 'STANDARD',
                    effective_from TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_rider_events_rider
                    ON rider_events(rider_id, effective_from DESC, recorded_at DESC, seq DESC);

                CREATE TABLE IF NOT EXISTS rules (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id TEXT UNIQUE NOT NULL,
                    country TEXT NOT NULL,
                    settlement_currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL DEFAULT 2,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    published_at TEXT NOT NULL,
                    tax_mode TEXT NOT NULL,
                    default_tax_rate TEXT NOT NULL,
                    category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
                    settlement_delay_days INTEGER NOT NULL DEFAULT 3,
                    commission_tiers_json TEXT NOT NULL DEFAULT '[]',
                    annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
                    ext_config_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_rules_country
                    ON rules(country, effective_from DESC, published_at DESC, seq DESC);

                CREATE TABLE IF NOT EXISTS processed_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    entity_id TEXT,
                    response_json TEXT,
                    recorded_at TEXT
                );

                CREATE TABLE IF NOT EXISTS pending_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    event_id TEXT UNIQUE NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pending_events_order
                    ON pending_events(order_id, seq ASC);

                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    event_id TEXT,
                    channel TEXT,
                    country TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    merchant_id TEXT,
                    agent_id TEXT,
                    rider_id TEXT,
                    order_currency TEXT NOT NULL,
                    settlement_currency TEXT,
                    currency_decimals INTEGER NOT NULL DEFAULT 2,
                    fx_rate_raw TEXT,
                    fx_rate_used TEXT,
                    tax_charged_raw TEXT,
                    coupons_json TEXT NOT NULL DEFAULT '[]',
                    delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
                    customer_paid_raw TEXT NOT NULL,
                    customer_paid_net TEXT,
                    goods_gross TEXT,
                    goods_net TEXT,
                    tax_amount TEXT,
                    tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
                    merchant_net TEXT,
                    platform_net TEXT,
                    agent_net TEXT,
                    rider_net TEXT,
                    rule_id_used TEXT,
                    status TEXT NOT NULL,
                    funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
                    release_id TEXT,
                    released_at TEXT,
                    released_recorded_at TEXT,
                    period TEXT,
                    ordered_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    completed_at TEXT,
                    cancelled_at TEXT,
                    cancel_stage TEXT,
                    fault_party TEXT,
                    settled_at TEXT,
                    settled_recorded_at TEXT,
                    settlement_delay_days INTEGER NOT NULL DEFAULT 3,
                    payload_json TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_orders_merchant_period
                    ON orders(merchant_id, period, status);
                CREATE INDEX IF NOT EXISTS idx_orders_country_stage
                    ON orders(country, funds_stage, status);
                CREATE INDEX IF NOT EXISTS idx_orders_store
                    ON orders(store_id);

                CREATE TABLE IF NOT EXISTS order_lines (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    line_id TEXT NOT NULL,
                    sku TEXT,
                    category TEXT NOT NULL,
                    unit_price TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    line_amount TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_order_lines_order
                    ON order_lines(order_id, seq ASC);

                CREATE TABLE IF NOT EXISTS ledger_entries (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT UNIQUE NOT NULL,
                    order_id TEXT,
                    entry_type TEXT NOT NULL,
                    period TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL DEFAULT 2,
                    merchant_id TEXT,
                    agent_id TEXT,
                    rider_id TEXT,
                    merchant_delta TEXT NOT NULL DEFAULT '0',
                    platform_delta TEXT NOT NULL DEFAULT '0',
                    agent_delta TEXT NOT NULL DEFAULT '0',
                    rider_delta TEXT NOT NULL DEFAULT '0',
                    tax_delta TEXT NOT NULL DEFAULT '0',
                    customer_cash_delta TEXT NOT NULL DEFAULT '0',
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    explanation TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_ledger_order
                    ON ledger_entries(order_id, seq ASC);
                CREATE INDEX IF NOT EXISTS idx_ledger_merchant_ccy
                    ON ledger_entries(merchant_id, currency, recorded_at);
                CREATE INDEX IF NOT EXISTS idx_ledger_agent_ccy
                    ON ledger_entries(agent_id, currency, recorded_at);
                CREATE INDEX IF NOT EXISTS idx_ledger_rider_ccy
                    ON ledger_entries(rider_id, currency, recorded_at);
                CREATE INDEX IF NOT EXISTS idx_ledger_period_ccy
                    ON ledger_entries(period, currency);

                CREATE TABLE IF NOT EXISTS settlement_releases (
                    release_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    release_until TEXT NOT NULL,
                    released_orders_count INTEGER NOT NULL DEFAULT 0,
                    recorded_at TEXT NOT NULL
                );

                -- Round 2 tables
                CREATE TABLE IF NOT EXISTS campaigns (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT UNIQUE NOT NULL,
                    country TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    budget_cap TEXT NOT NULL,
                    budget_used TEXT NOT NULL DEFAULT '0',
                    orders_count INTEGER NOT NULL DEFAULT 0,
                    platform_ratio TEXT NOT NULL DEFAULT '1',
                    agent_ratio TEXT NOT NULL DEFAULT '0',
                    merchant_ratio TEXT NOT NULL DEFAULT '0',
                    min_order_amount TEXT NOT NULL DEFAULT '0',
                    allowed_categories_json TEXT NOT NULL DEFAULT '[]',
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS campaign_usages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    subsidy_amount TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'USED',
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_campaign_usages_camp
                    ON campaign_usages(campaign_id, recorded_at);
                CREATE INDEX IF NOT EXISTS idx_campaign_usages_order
                    ON campaign_usages(order_id);

                CREATE TABLE IF NOT EXISTS coupons (
                    coupon_id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    discount_amount TEXT NOT NULL,
                    user_id TEXT,
                    expires_at TEXT,
                    status TEXT NOT NULL DEFAULT 'ISSUED',
                    used_order_id TEXT,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS contracts (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    contract_id TEXT UNIQUE NOT NULL,
                    target_id TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    commission_tiers_json TEXT NOT NULL DEFAULT '[]',
                    settlement_delay_days INTEGER,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_contracts_target
                    ON contracts(target_id, target_type, effective_from DESC, recorded_at DESC, seq DESC);

                CREATE TABLE IF NOT EXISTS order_refunds (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    refund_id TEXT UNIQUE NOT NULL,
                    event_id TEXT UNIQUE NOT NULL,
                    order_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    line_refunds_json TEXT NOT NULL DEFAULT '[]',
                    refund_items_amount TEXT NOT NULL DEFAULT '0',
                    refund_delivery_amount TEXT NOT NULL DEFAULT '0',
                    refund_tax_amount TEXT,
                    total_refund_to_customer TEXT NOT NULL DEFAULT '0',
                    merchant_delta TEXT NOT NULL DEFAULT '0',
                    platform_delta TEXT NOT NULL DEFAULT '0',
                    agent_delta TEXT NOT NULL DEFAULT '0',
                    rider_delta TEXT NOT NULL DEFAULT '0',
                    tax_delta TEXT NOT NULL DEFAULT '0',
                    customer_cash_delta TEXT NOT NULL DEFAULT '0',
                    status TEXT NOT NULL DEFAULT 'APPLIED',
                    refunded_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_order_refunds_order
                    ON order_refunds(order_id, seq ASC);

                CREATE TABLE IF NOT EXISTS pending_refunds (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    order_id TEXT NOT NULL,
                    refund_id TEXT UNIQUE NOT NULL,
                    event_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_pending_refunds_order
                    ON pending_refunds(order_id, seq ASC);

                CREATE TABLE IF NOT EXISTS delivery_adjustments (
                    adjustment_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    extra_rider_payout TEXT NOT NULL,
                    platform_share_ratio TEXT NOT NULL,
                    agent_share_ratio TEXT NOT NULL,
                    reason TEXT,
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS disputes (
                    dispute_id TEXT PRIMARY KEY,
                    order_id TEXT,
                    merchant_id TEXT NOT NULL,
                    agent_id TEXT,
                    currency TEXT NOT NULL,
                    freeze_amount TEXT NOT NULL,
                    frozen_remaining TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    verdict TEXT,
                    penalty_total TEXT NOT NULL DEFAULT '0',
                    merchant_penalty_ratio TEXT NOT NULL DEFAULT '1',
                    reason TEXT,
                    opened_at TEXT NOT NULL,
                    resolved_at TEXT,
                    recorded_at TEXT NOT NULL,
                    resolved_recorded_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_disputes_merchant_ccy
                    ON disputes(merchant_id, currency, status);

                CREATE TABLE IF NOT EXISTS value_added_charges (
                    charge_id TEXT PRIMARY KEY,
                    merchant_id TEXT NOT NULL,
                    country TEXT,
                    currency TEXT NOT NULL,
                    service_type TEXT,
                    amount_ex_tax TEXT NOT NULL,
                    tax_rate TEXT NOT NULL,
                    tax_amount TEXT NOT NULL,
                    total_charged TEXT NOT NULL,
                    debt_incurred TEXT NOT NULL DEFAULT '0',
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS debt_clawbacks (
                    clawback_id TEXT PRIMARY KEY,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    recovered_amount TEXT NOT NULL,
                    remaining_debt TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bracket_settlements (
                    settlement_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    adjustments_json TEXT NOT NULL DEFAULT '[]'
                );

                -- Round 3 tables
                CREATE TABLE IF NOT EXISTS fx_rates (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    base_currency TEXT NOT NULL,
                    quote_currency TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    spread_bps INTEGER NOT NULL DEFAULT 0,
                    effective_date TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fx_rates_pair
                    ON fx_rates(base_currency, quote_currency, effective_date DESC, recorded_at DESC, id DESC);

                CREATE TABLE IF NOT EXISTS store_transfers (
                    transfer_id TEXT PRIMARY KEY,
                    store_id TEXT NOT NULL,
                    old_merchant_id TEXT,
                    old_agent_id TEXT,
                    new_merchant_id TEXT NOT NULL,
                    new_agent_id TEXT,
                    transfer_mode TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_store_transfers_store
                    ON store_transfers(store_id, effective_from DESC);

                CREATE TABLE IF NOT EXISTS withdrawals (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    withdrawal_id TEXT UNIQUE NOT NULL,
                    entity_id TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    payout_currency TEXT NOT NULL,
                    payout_amount TEXT NOT NULL,
                    fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
                    spread_bps_used INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    requested_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    reconciled_at TEXT,
                    returned_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_withdrawals_entity_ccy
                    ON withdrawals(entity_id, currency, status);
                CREATE INDEX IF NOT EXISTS idx_withdrawals_entity_payout
                    ON withdrawals(entity_id, payout_currency, status);

                CREATE TABLE IF NOT EXISTS bank_statements (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    bank_txn_id TEXT UNIQUE NOT NULL,
                    batch_id TEXT,
                    entity_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    paid_amount TEXT NOT NULL,
                    bank_fee TEXT NOT NULL DEFAULT '0',
                    paid_at TEXT NOT NULL,
                    withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
                    matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bank_statements_entity
                    ON bank_statements(entity_id, currency, status);

                CREATE TABLE IF NOT EXISTS bank_returns (
                    return_id TEXT PRIMARY KEY,
                    withdrawal_id TEXT NOT NULL,
                    return_fee TEXT NOT NULL DEFAULT '0',
                    reason TEXT,
                    returned_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS closed_periods (
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    entry_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (country, period)
                );

                CREATE TABLE IF NOT EXISTS rebate_recalculations (
                    recalc_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    resolved_period TEXT NOT NULL,
                    recalculated_at TEXT NOT NULL,
                    adjustments_json TEXT NOT NULL DEFAULT '[]'
                );
                """
            )

            # Online non-destructive column migrations for Round 1 -> Round 2 -> Round 3
            ensure_columns(
                conn,
                "orders",
                {
                    "coupon_discount_total": "TEXT NOT NULL DEFAULT '0'",
                    "coupon_platform_share": "TEXT NOT NULL DEFAULT '0'",
                    "coupon_agent_share": "TEXT NOT NULL DEFAULT '0'",
                    "coupon_merchant_share": "TEXT NOT NULL DEFAULT '0'",
                    "effective_goods_net": "TEXT",
                    "platform_comm_booked": "TEXT NOT NULL DEFAULT '0'",
                    "agent_comm_booked": "TEXT NOT NULL DEFAULT '0'",
                    "contract_id_used": "TEXT",
                    "cust_delivery_fee": "TEXT NOT NULL DEFAULT '0'",
                    "rider_payout_booked": "TEXT NOT NULL DEFAULT '0'",
                    "refunded_items_total": "TEXT NOT NULL DEFAULT '0'",
                    "refunded_delivery_total": "TEXT NOT NULL DEFAULT '0'",
                    "refunded_tax_total": "TEXT NOT NULL DEFAULT '0'",
                    "refunded_customer_total": "TEXT NOT NULL DEFAULT '0'",
                    "orig_merchant_id": "TEXT",
                    "orig_agent_id": "TEXT",
                },
            )
            ensure_columns(
                conn,
                "ledger_entries",
                {
                    "country": "TEXT",
                },
            )
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_round', '3')"
            )
            conn.commit()
        finally:
            conn.close()
