# -*- coding: utf-8 -*-
"""数据库表结构定义与非破坏性在线平滑升级管理（支持 R1 → R2 → R3 平滑迁移）。"""
from __future__ import annotations

import sqlite3

CURRENT_SCHEMA_VERSION = 3


def ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    """幂等检查并在已有表上安全追加字段，严禁 DROP TABLE 清库。"""
    existing = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    if column not in existing:
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {column} {col_def}')


def init_schema(conn: sqlite3.Connection) -> None:
    """幂等创建基础表、索引并执行增量迁表。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS idempotency_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            response_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS org_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT UNIQUE NOT NULL,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            metadata_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_org_versions_lookup
            ON org_versions(node_id, effective_from_utc, recorded_at_utc, seq);

        CREATE TABLE IF NOT EXISTS store_status_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_store_status_lookup
            ON store_status_events(store_id, effective_from_utc, recorded_at_utc, seq);

        CREATE TABLE IF NOT EXISTS rider_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rider_versions_lookup
            ON rider_versions(rider_id, effective_from_utc, recorded_at_utc, seq);

        CREATE TABLE IF NOT EXISTS rules (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT UNIQUE NOT NULL,
            country TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            effective_to TEXT,
            effective_to_utc TEXT,
            published_at TEXT NOT NULL,
            published_at_utc TEXT NOT NULL,
            tax_mode TEXT NOT NULL,
            default_tax_rate TEXT NOT NULL,
            category_tax_rates_json TEXT NOT NULL,
            settlement_delay_days INTEGER NOT NULL,
            commission_tiers_json TEXT NOT NULL,
            annual_rebate_tiers_json TEXT NOT NULL,
            ext_config_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_rules_lookup
            ON rules(country, effective_from_utc, published_at_utc, seq);

        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL,
            channel TEXT NOT NULL,
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT,
            fx_rate_used TEXT,
            tax_charged TEXT,
            coupons_json TEXT NOT NULL,
            delivery_pricing_json TEXT NOT NULL,
            customer_paid TEXT NOT NULL,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            rule_id_used TEXT,
            settlement_delay_days INTEGER,
            merchant_id_at_occ TEXT,
            agent_id_at_occ TEXT,
            rider_tier_at_occ TEXT,
            goods_net TEXT,
            tax_amount TEXT,
            tax_breakdown_json TEXT,
            splits_json TEXT,
            ordered_at TEXT NOT NULL,
            ordered_at_utc TEXT NOT NULL,
            occurred_at TEXT,
            occurred_at_utc TEXT,
            settled_recorded_at TEXT,
            settled_recorded_at_utc TEXT,
            release_id TEXT,
            released_at TEXT,
            released_at_utc TEXT,
            release_recorded_at TEXT,
            release_recorded_at_utc TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_orders_release
            ON orders(country, funds_stage, status, occurred_at_utc);
        CREATE INDEX IF NOT EXISTS idx_orders_merchant_period
            ON orders(merchant_id_at_occ, country, status, occurred_at_utc);
        CREATE INDEX IF NOT EXISTS idx_orders_store
            ON orders(store_id, status);

        CREATE TABLE IF NOT EXISTS order_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            line_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            category TEXT NOT NULL,
            unit_price TEXT NOT NULL,
            qty INTEGER NOT NULL,
            line_index INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_order_lines_order
            ON order_lines(order_id, line_index);

        CREATE TABLE IF NOT EXISTS pending_order_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_id TEXT UNIQUE NOT NULL,
            payload_json TEXT NOT NULL,
            created_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_pending_order_events_order
            ON pending_order_events(order_id, id);

        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT UNIQUE NOT NULL,
            order_id TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            period TEXT NOT NULL,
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
            occurred_at TEXT NOT NULL,
            occurred_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            explanation TEXT NOT NULL,
            meta_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ledger_order
            ON ledger_entries(order_id, seq);
        CREATE INDEX IF NOT EXISTS idx_ledger_recorded
            ON ledger_entries(recorded_at_utc, seq);
        CREATE INDEX IF NOT EXISTS idx_ledger_merchant_period
            ON ledger_entries(merchant_id, period, currency);

        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT,
            release_until TEXT NOT NULL,
            release_until_utc TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS account_balances (
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            pending_balance TEXT NOT NULL,
            settled_balance TEXT NOT NULL,
            frozen_balance TEXT NOT NULL,
            debt_balance TEXT NOT NULL,
            withdrawn_total TEXT NOT NULL,
            pending_withdrawal TEXT NOT NULL,
            PRIMARY KEY (entity_id, currency)
        );

        CREATE TABLE IF NOT EXISTS account_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            movement_type TEXT NOT NULL,
            pending_delta TEXT NOT NULL,
            settled_delta TEXT NOT NULL,
            frozen_delta TEXT NOT NULL,
            debt_delta TEXT NOT NULL,
            withdrawn_delta TEXT NOT NULL,
            pending_withdrawal_delta TEXT NOT NULL,
            ref_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_account_movements_lookup
            ON account_movements(entity_id, currency, recorded_at_utc, id);

        -- Round 2 新增业务表
        CREATE TABLE IF NOT EXISTS campaigns (
            campaign_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            budget_cap TEXT NOT NULL,
            platform_ratio TEXT NOT NULL,
            agent_ratio TEXT NOT NULL,
            merchant_ratio TEXT NOT NULL,
            min_order_amount TEXT NOT NULL,
            allowed_categories_json TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            effective_to TEXT,
            effective_to_utc TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT,
            expires_at TEXT NOT NULL,
            expires_at_utc TEXT NOT NULL,
            status TEXT NOT NULL,
            used_by_order_id TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS campaign_usages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            coupon_id TEXT,
            subsidy_amount TEXT NOT NULL,
            status TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_campaign_usages_lookup
            ON campaign_usages(campaign_id, status, recorded_at_utc);
        CREATE INDEX IF NOT EXISTS idx_campaign_usages_order
            ON campaign_usages(order_id);

        CREATE TABLE IF NOT EXISTS contract_overrides (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id TEXT UNIQUE NOT NULL,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL,
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            effective_to TEXT,
            effective_to_utc TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_contract_overrides_lookup
            ON contract_overrides(target_type, target_id, effective_from_utc, recorded_at_utc, seq);

        CREATE TABLE IF NOT EXISTS order_refunds (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT UNIQUE NOT NULL,
            event_id TEXT UNIQUE NOT NULL,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            line_refunds_json TEXT NOT NULL,
            refund_items_amount TEXT NOT NULL,
            refund_delivery_amount TEXT NOT NULL,
            refund_tax_amount TEXT NOT NULL,
            total_refund_to_customer TEXT NOT NULL,
            merchant_delta TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            tax_delta TEXT NOT NULL,
            comm_base_reversed TEXT NOT NULL,
            comm_plat_reversed TEXT NOT NULL,
            comm_agent_reversed TEXT NOT NULL,
            status TEXT NOT NULL,
            refunded_at TEXT NOT NULL,
            refunded_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_order_refunds_order
            ON order_refunds(order_id, seq);

        CREATE TABLE IF NOT EXISTS delivery_adjustments (
            adjustment_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            extra_rider_payout TEXT NOT NULL,
            platform_share TEXT NOT NULL,
            agent_share TEXT NOT NULL,
            reason TEXT,
            occurred_at TEXT NOT NULL,
            occurred_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            orig_freeze_amount TEXT NOT NULL,
            frozen_amount TEXT NOT NULL,
            status TEXT NOT NULL,
            verdict TEXT,
            penalty_total TEXT NOT NULL,
            merchant_penalty_ratio TEXT,
            reason TEXT,
            opened_at TEXT NOT NULL,
            opened_at_utc TEXT NOT NULL,
            opened_recorded_at TEXT NOT NULL,
            opened_recorded_at_utc TEXT NOT NULL,
            resolved_at TEXT,
            resolved_at_utc TEXT,
            resolved_recorded_at TEXT,
            resolved_recorded_at_utc TEXT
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
            period TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_vas_merchant_period
            ON value_added_charges(merchant_id, period, currency);

        CREATE TABLE IF NOT EXISTS debt_clawbacks (
            clawback_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            recovered_amount TEXT NOT NULL,
            remaining_debt TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS period_bracket_settlements (
            settlement_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            response_json TEXT NOT NULL,
            settled_at TEXT NOT NULL,
            settled_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        -- Round 3 新增业务表
        CREATE TABLE IF NOT EXISTS fx_rates (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            base_currency TEXT NOT NULL,
            quote_currency TEXT NOT NULL,
            rate TEXT NOT NULL,
            spread_bps INTEGER NOT NULL,
            effective_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_fx_rates_lookup
            ON fx_rates(base_currency, quote_currency, effective_date, recorded_at_utc, seq);

        CREATE TABLE IF NOT EXISTS store_transfers (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id TEXT UNIQUE NOT NULL,
            store_id TEXT NOT NULL,
            old_merchant_id TEXT,
            old_agent_id TEXT,
            new_merchant_id TEXT NOT NULL,
            new_agent_id TEXT,
            transfer_mode TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_store_transfers_lookup
            ON store_transfers(store_id, effective_from_utc, recorded_at_utc, seq);

        CREATE TABLE IF NOT EXISTS withdrawals (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            withdrawal_id TEXT UNIQUE NOT NULL,
            entity_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            payout_currency TEXT NOT NULL,
            payout_amount TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL,
            spread_bps INTEGER NOT NULL,
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            requested_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL,
            reconciled_at TEXT,
            reconciled_at_utc TEXT,
            returned_at TEXT,
            returned_at_utc TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_withdrawals_entity
            ON withdrawals(entity_id, payout_currency, status, requested_at_utc);

        CREATE TABLE IF NOT EXISTS bank_statements (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_txn_id TEXT UNIQUE NOT NULL,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL,
            target_total TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            paid_at_utc TEXT NOT NULL,
            withdrawal_ids_json TEXT NOT NULL,
            matched_withdrawal_ids_json TEXT NOT NULL,
            status TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bank_statements_status
            ON bank_statements(status, entity_id, currency, seq);

        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT,
            returned_at TEXT NOT NULL,
            returned_at_utc TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_utc TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            closed_at_utc TEXT NOT NULL,
            entry_count INTEGER NOT NULL,
            PRIMARY KEY (country, period)
        );

        CREATE TABLE IF NOT EXISTS rebate_recalculations (
            recalc_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            resolved_period TEXT NOT NULL,
            response_json TEXT NOT NULL,
            recalculated_at TEXT NOT NULL,
            recalculated_at_utc TEXT NOT NULL
        );
        """
    )

    # 对前序轮次既有表执行幂等在线增量加列
    ensure_column(conn, "orders", "commission_base_gmv", "TEXT")
    ensure_column(conn, "orders", "merchant_coupon_discount", "TEXT DEFAULT '0'")
    ensure_column(conn, "orders", "platform_coupon_subsidy", "TEXT DEFAULT '0'")
    ensure_column(conn, "orders", "agent_coupon_subsidy", "TEXT DEFAULT '0'")
    ensure_column(conn, "orders", "commission_charged_platform", "TEXT")
    ensure_column(conn, "orders", "commission_charged_agent", "TEXT")
    ensure_column(conn, "orders", "line_allocations_json", "TEXT")
    ensure_column(conn, "orders", "refunded_items_total", "TEXT DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_delivery_total", "TEXT DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_tax_total", "TEXT DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_customer_total", "TEXT DEFAULT '0'")

    ensure_column(conn, "order_lines", "merchant_discount", "TEXT DEFAULT '0'")
    ensure_column(conn, "order_lines", "platform_subsidy", "TEXT DEFAULT '0'")
    ensure_column(conn, "order_lines", "agent_subsidy", "TEXT DEFAULT '0'")
    ensure_column(conn, "order_lines", "refunded_amount", "TEXT DEFAULT '0'")

    ensure_column(conn, "ledger_entries", "country", "TEXT")

    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
        (str(CURRENT_SCHEMA_VERSION),),
    )
