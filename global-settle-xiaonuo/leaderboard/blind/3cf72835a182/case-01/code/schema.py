# -*- coding: utf-8 -*-
"""Idempotent SQLite schema initialization and non-destructive migrations."""
from __future__ import annotations

import sqlite3


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def init_schema(conn: sqlite3.Connection) -> None:
    """Create tables and indexes idempotently without dropping existing data."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS org_changes (
            change_id TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_from, recorded_at);
        CREATE INDEX IF NOT EXISTS idx_org_changes_parent ON org_changes(parent_id);

        CREATE TABLE IF NOT EXISTS store_status_events (
            event_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id, effective_from, recorded_at);

        CREATE TABLE IF NOT EXISTS rider_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rider_profiles_rider ON rider_profiles(rider_id, effective_from, recorded_at);

        CREATE TABLE IF NOT EXISTS rules (
            rule_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            published_at TEXT NOT NULL,
            tax_mode TEXT NOT NULL,
            default_tax_rate TEXT NOT NULL,
            category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
            settlement_delay_days INTEGER NOT NULL DEFAULT 0,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
            ext_config_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from, published_at);

        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT UNIQUE,
            channel TEXT,
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            merchant_id TEXT,
            agent_id TEXT,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            rule_id_used TEXT,
            lines_json TEXT NOT NULL,
            tax_charged TEXT,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
            customer_paid TEXT NOT NULL,
            ordered_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'CREATED',
            funds_stage TEXT NOT NULL DEFAULT 'PENDING',
            completed_at TEXT,
            cancelled_at TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            released_at TEXT,
            release_id TEXT,
            goods_net TEXT NOT NULL DEFAULT '0',
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            splits_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id);
        CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id, status, completed_at);
        CREATE INDEX IF NOT EXISTS idx_orders_country_stage ON orders(country, status, funds_stage);

        CREATE TABLE IF NOT EXISTS order_events_log (
            event_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events_log(order_id);

        CREATE TABLE IF NOT EXISTS pending_order_events (
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (order_id, event_type)
        );

        CREATE TABLE IF NOT EXISTS ledger_entries (
            entry_id TEXT PRIMARY KEY,
            order_id TEXT,
            entry_type TEXT NOT NULL,
            period TEXT NOT NULL,
            currency TEXT NOT NULL,
            merchant_id TEXT,
            agent_id TEXT,
            rider_id TEXT,
            merchant_delta TEXT NOT NULL DEFAULT '0',
            platform_delta TEXT NOT NULL DEFAULT '0',
            agent_delta TEXT NOT NULL DEFAULT '0',
            rider_delta TEXT NOT NULL DEFAULT '0',
            tax_delta TEXT NOT NULL DEFAULT '0',
            customer_cash_delta TEXT NOT NULL DEFAULT '0',
            funds_stage TEXT NOT NULL DEFAULT 'PENDING',
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT ''
        );
        CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id);
        CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, currency);
        CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, currency);
        CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency);

        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL DEFAULT 0
        );

        -- Round 2 tables
        CREATE TABLE IF NOT EXISTS campaigns (
            campaign_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            budget_cap TEXT NOT NULL,
            budget_used TEXT NOT NULL DEFAULT '0',
            orders_count INTEGER NOT NULL DEFAULT 0,
            platform_ratio TEXT NOT NULL DEFAULT '0',
            agent_ratio TEXT NOT NULL DEFAULT '0',
            merchant_ratio TEXT NOT NULL DEFAULT '0',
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
            user_id TEXT,
            expires_at TEXT,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            recorded_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS campaign_budget_holds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'HELD',
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_camp_holds_order ON campaign_budget_holds(order_id);

        CREATE TABLE IF NOT EXISTS contract_overrides (
            contract_id TEXT PRIMARY KEY,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_contract_target ON contract_overrides(target_id, target_type);

        CREATE TABLE IF NOT EXISTS order_refunds (
            refund_id TEXT PRIMARY KEY,
            event_id TEXT UNIQUE,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            line_refunds_json TEXT NOT NULL DEFAULT '[]',
            refund_items_amount TEXT,
            refund_delivery_amount TEXT NOT NULL DEFAULT '0',
            refund_tax_amount TEXT,
            total_refund_to_customer TEXT NOT NULL,
            fx_rate TEXT,
            status TEXT NOT NULL DEFAULT 'APPLIED',
            refunded_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            deltas_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id);

        CREATE TABLE IF NOT EXISTS pending_refunds (
            refund_id TEXT PRIMARY KEY,
            event_id TEXT UNIQUE,
            order_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refunds(order_id);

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
            currency TEXT NOT NULL,
            freeze_amount TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT NOT NULL DEFAULT '1',
            reason TEXT,
            opened_at TEXT NOT NULL,
            resolved_at TEXT,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, status);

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
            debt_incurred TEXT NOT NULL DEFAULT '0',
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_vas_merchant ON value_added_charges(merchant_id, currency);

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
            result_json TEXT NOT NULL DEFAULT '{}'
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
        CREATE INDEX IF NOT EXISTS idx_fx_pair ON fx_rates(base_currency, quote_currency, effective_date, recorded_at);

        CREATE TABLE IF NOT EXISTS store_transfers (
            transfer_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            old_merchant_id TEXT,
            new_merchant_id TEXT NOT NULL,
            new_agent_id TEXT,
            transfer_mode TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from);

        CREATE TABLE IF NOT EXISTS withdrawals (
            withdrawal_id TEXT PRIMARY KEY,
            entity_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            payout_currency TEXT NOT NULL,
            payout_amount TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            status TEXT NOT NULL DEFAULT 'PENDING',
            requested_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            reconciled_at TEXT,
            returned_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, currency, status);

        CREATE TABLE IF NOT EXISTS bank_statements (
            bank_txn_id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL DEFAULT '0',
            paid_at TEXT NOT NULL,
            withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'UNMATCHED',
            recorded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bank_stmt_entity ON bank_statements(entity_id, currency, status);

        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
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

        CREATE TABLE IF NOT EXISTS rebate_recalcs (
            recalc_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            resolved_period TEXT NOT NULL,
            recalculated_at TEXT NOT NULL,
            result_json TEXT NOT NULL DEFAULT '{}'
        );
        """
    )

    # Non-destructive incremental column upgrades
    _ensure_column(conn, "orders", "effective_gmv", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "platform_comm", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "agent_comm", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "coupons_applied_json", "TEXT NOT NULL DEFAULT '[]'")
    _ensure_column(conn, "orders", "refunded_total", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "refunded_gmv", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "refunded_platform_comm", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "refunded_agent_comm", "TEXT NOT NULL DEFAULT '0'")
    _ensure_column(conn, "orders", "settlement_delay_days_used", "INTEGER DEFAULT NULL")
    _ensure_column(conn, "ledger_entries", "country", "TEXT DEFAULT NULL")
