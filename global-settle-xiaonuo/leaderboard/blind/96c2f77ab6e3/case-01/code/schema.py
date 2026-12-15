"""Idempotent schema creation and non-destructive online migrations."""
from __future__ import annotations

import sqlite3


DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orgs (
    node_id TEXT PRIMARY KEY,
    node_type TEXT NOT NULL,
    parent_id TEXT,
    country TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS org_history (
    change_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    node_type TEXT NOT NULL,
    parent_id TEXT,
    country TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS store_status (
    store_id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS store_status_history (
    event_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS riders (
    rider_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    country TEXT NOT NULL,
    tier TEXT NOT NULL DEFAULT 'STANDARD',
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rider_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    rider_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    country TEXT NOT NULL,
    tier TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    UNIQUE(rider_id, effective_from, recorded_at)
);
CREATE TABLE IF NOT EXISTS rules (
    rule_id TEXT PRIMARY KEY,
    country TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    published_at TEXT NOT NULL,
    rule_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    order_id TEXT,
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    create_event_id TEXT NOT NULL,
    channel TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL,
    store_id TEXT NOT NULL,
    merchant_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    rider_id TEXT,
    order_currency TEXT NOT NULL,
    ordered_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    status TEXT NOT NULL,
    terminal_event_id TEXT,
    terminal_at TEXT,
    settlement_at TEXT,
    released_at TEXT,
    release_id TEXT,
    rule_id TEXT,
    settlement_currency TEXT,
    currency_decimals INTEGER NOT NULL DEFAULT 2,
    fx_rate TEXT NOT NULL DEFAULT '1.0000',
    payload_json TEXT NOT NULL,
    splits_json TEXT,
    tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
    attribution_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS pending_events (
    order_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    event_id TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY(order_id, event_type)
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    recorded_at TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS releases (
    release_id TEXT PRIMARY KEY,
    country TEXT NOT NULL,
    release_until TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_status_time ON orders(status, settlement_at);
CREATE INDEX IF NOT EXISTS idx_orders_country_status ON orders(country, status);
CREATE INDEX IF NOT EXISTS idx_orders_store_time ON orders(store_id, ordered_at);
CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, entry_id);
CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, currency);
CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, currency);
CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency);
CREATE INDEX IF NOT EXISTS idx_org_history_node ON org_history(node_id, effective_from, recorded_at);
CREATE INDEX IF NOT EXISTS idx_rules_country_time ON rules(country, effective_from, published_at);
"""


ROUND2_DDL = """
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id TEXT PRIMARY KEY,
    country TEXT NOT NULL,
    currency TEXT NOT NULL,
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
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS coupons (
    coupon_id TEXT PRIMARY KEY,
    campaign_id TEXT NOT NULL,
    discount_amount TEXT NOT NULL,
    user_id TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ISSUED',
    order_id TEXT,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contracts (
    contract_id TEXT PRIMARY KEY,
    target_id TEXT NOT NULL,
    target_type TEXT NOT NULL,
    commission_tiers_json TEXT NOT NULL,
    settlement_delay_days INTEGER NOT NULL DEFAULT 0,
    effective_from TEXT NOT NULL,
    effective_to TEXT,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    order_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    total_refund_to_customer TEXT NOT NULL,
    currency TEXT NOT NULL,
    status TEXT NOT NULL,
    refunded_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS pending_refunds (
    refund_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL UNIQUE,
    order_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    refunded_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_adjustments (
    adjustment_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    extra_rider_payout TEXT NOT NULL,
    platform_delta TEXT NOT NULL,
    agent_delta TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS disputes (
    dispute_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    merchant_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    freeze_amount TEXT NOT NULL,
    status TEXT NOT NULL,
    verdict TEXT,
    penalty_total TEXT NOT NULL DEFAULT '0',
    reason TEXT NOT NULL DEFAULT '',
    opened_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    resolved_at TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS value_added_charges (
    charge_id TEXT PRIMARY KEY,
    merchant_id TEXT NOT NULL,
    country TEXT NOT NULL,
    currency TEXT NOT NULL,
    service_type TEXT NOT NULL,
    amount_ex_tax TEXT NOT NULL,
    tax_rate TEXT NOT NULL,
    tax_amount TEXT NOT NULL,
    total_charged TEXT NOT NULL,
    debt_incurred TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clawbacks (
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
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, status);
CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id, target_type, effective_from);
"""


ROUND3_DDL = """
CREATE TABLE IF NOT EXISTS fx_rates (
    base_currency TEXT NOT NULL,
    quote_currency TEXT NOT NULL,
    rate TEXT NOT NULL,
    spread_bps INTEGER NOT NULL DEFAULT 0,
    effective_date TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY(base_currency, quote_currency, effective_date)
);
CREATE TABLE IF NOT EXISTS store_transfers (
    transfer_id TEXT PRIMARY KEY,
    store_id TEXT NOT NULL,
    old_merchant_id TEXT NOT NULL,
    old_agent_id TEXT NOT NULL,
    new_merchant_id TEXT NOT NULL,
    new_agent_id TEXT NOT NULL,
    transfer_mode TEXT NOT NULL,
    effective_from TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS withdrawals (
    withdrawal_id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    payout_currency TEXT NOT NULL,
    payout_amount TEXT NOT NULL,
    status TEXT NOT NULL,
    requested_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    reconciled_at TEXT,
    returned_at TEXT
);
CREATE TABLE IF NOT EXISTS reconciliation_batches (
    batch_id TEXT PRIMARY KEY,
    recorded_at TEXT NOT NULL,
    result_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_statements (
    bank_txn_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    currency TEXT NOT NULL,
    paid_amount TEXT NOT NULL,
    bank_fee TEXT NOT NULL,
    paid_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    status TEXT NOT NULL,
    withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
    matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS bank_returns (
    return_id TEXT PRIMARY KEY,
    withdrawal_id TEXT NOT NULL,
    return_fee TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    returned_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS closed_periods (
    country TEXT NOT NULL,
    period TEXT NOT NULL,
    closed_at TEXT NOT NULL,
    entry_count INTEGER NOT NULL,
    PRIMARY KEY(country, period)
);
CREATE TABLE IF NOT EXISTS rebate_recalculations (
    recalc_id TEXT PRIMARY KEY,
    country TEXT NOT NULL,
    year INTEGER NOT NULL,
    recalculated_at TEXT NOT NULL,
    resolved_period TEXT NOT NULL,
    result_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_withdrawals_entity_status ON withdrawals(entity_id,currency,status,requested_at);
CREATE INDEX IF NOT EXISTS idx_bank_statements_status ON bank_statements(entity_id,currency,status);
CREATE INDEX IF NOT EXISTS idx_transfers_store ON store_transfers(store_id,effective_from);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f'PRAGMA table_info("{table}")')}


def ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = _columns(conn, table)
    for name, declaration in columns.items():
        if name not in existing:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{name}" {declaration}')


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(DDL)
    conn.executescript(ROUND2_DDL)
    conn.executescript(ROUND3_DDL)
    # Migration hooks are intentionally additive. Never DROP or rebuild a live table.
    ensure_columns(conn, "orders", {
        "attribution_json": "TEXT NOT NULL DEFAULT '{}'",
        "tax_breakdown_json": "TEXT NOT NULL DEFAULT '{}'",
        "line_settlements_json": "TEXT NOT NULL DEFAULT '{}'",
    })
    ensure_columns(conn, "ledger_entries", {
        "funds_stage": "TEXT NOT NULL DEFAULT 'PENDING'",
    })
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_funds ON ledger_entries(funds_stage, currency)")
    conn.execute(
        "UPDATE ledger_entries SET funds_stage='RELEASED' WHERE funds_stage='PENDING' AND EXISTS "
        "(SELECT 1 FROM orders o WHERE o.order_id=ledger_entries.order_id AND o.released_at IS NOT NULL)"
    )
    version = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
    conn.execute(
        "INSERT INTO schema_meta(key,value) VALUES('schema_version','1') "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
    )
    conn.commit()
