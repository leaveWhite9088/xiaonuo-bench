# -*- coding: utf-8 -*-
"""SQLite 数据库表结构初始化与在线非破坏性平滑迁移管理（支持 Round 1 → Round 2 → Round 3 全量升级）。"""
from __future__ import annotations

import sqlite3


def table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return {row["name"] for row in rows}


def ensure_column(conn: sqlite3.Connection, table_name: str, col_name: str, col_ddl: str) -> None:
    """在线增量加列：仅在列不存在时执行 ALTER TABLE，严禁删表重建。"""
    if col_name not in table_columns(conn, table_name):
        conn.execute(f'ALTER TABLE "{table_name}" ADD COLUMN {col_name} {col_ddl}')


def init_and_migrate_schema(conn: sqlite3.Connection) -> None:
    """幂等建表与在线非破坏性增量迁移，保障三轮演进保留全部历史业务数据。"""
    # ==================== Round 1 核心表 ====================
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS org_nodes_history (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_org_node_eff ON org_nodes_history(node_id, effective_from, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_org_parent ON org_nodes_history(parent_id, effective_from)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_status_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_store_status_eff ON store_status_events(store_id, effective_from, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rider_profiles_history (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            UNIQUE(rider_id, effective_from, recorded_at)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rider_eff ON rider_profiles_history(rider_id, effective_from, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rider_agent ON rider_profiles_history(agent_id)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS country_rules (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT NOT NULL UNIQUE,
            country TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            effective_to TEXT,
            effective_to_raw TEXT,
            published_at TEXT NOT NULL,
            published_at_raw TEXT NOT NULL,
            tax_mode TEXT NOT NULL,
            default_tax_rate TEXT NOT NULL,
            category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
            settlement_delay_days INTEGER NOT NULL DEFAULT 0,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
            ext_config_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rules_country_eff ON country_rules(country, effective_from, published_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rules_currency ON country_rules(settlement_currency)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT NOT NULL UNIQUE,
            channel TEXT NOT NULL DEFAULT 'APP',
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            merchant_id_at_occurrence TEXT NOT NULL,
            agent_id_at_occurrence TEXT NOT NULL,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            rule_id_used TEXT NOT NULL,
            lines_json TEXT NOT NULL,
            tax_charged TEXT,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_pricing_json TEXT NOT NULL,
            customer_paid_order TEXT NOT NULL,
            ordered_at TEXT NOT NULL,
            ordered_at_raw TEXT NOT NULL,
            created_recorded_at TEXT NOT NULL,
            created_recorded_at_raw TEXT NOT NULL,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL DEFAULT 'NONE',
            settled_at TEXT,
            settled_at_raw TEXT,
            settled_recorded_at TEXT,
            settled_recorded_at_raw TEXT,
            settle_event_id TEXT,
            settle_period TEXT,
            item_net_settled TEXT NOT NULL DEFAULT '0',
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            release_eligible_at TEXT,
            released_at TEXT,
            released_recorded_at TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, release_eligible_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id_at_occurrence, status, settle_period)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_order_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            applied INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_events_order ON pending_order_events(order_id, applied)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT NOT NULL UNIQUE,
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
            occurred_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, currency, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, currency, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_currency ON ledger_entries(currency, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL
        )
        """
    )

    # ==================== Round 2 在线非破坏性增量加列与新表 ====================
    ensure_column(conn, "orders", "resolved_coupons_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(conn, "orders", "commission_base_settled", "TEXT")
    ensure_column(conn, "orders", "platform_comm_settled", "TEXT")
    ensure_column(conn, "orders", "agent_comm_settled", "TEXT")
    ensure_column(conn, "orders", "merchant_coupon_share", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "platform_coupon_share", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "agent_coupon_share", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "cust_delivery_settled", "TEXT")
    ensure_column(conn, "orders", "rider_settled", "TEXT")
    ensure_column(conn, "orders", "tax_settled_total", "TEXT")
    ensure_column(conn, "orders", "customer_paid_settled", "TEXT")

    ensure_column(conn, "ledger_entries", "comm_platform_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "comm_agent_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "gmv_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "tax_breakdown_json", "TEXT NOT NULL DEFAULT '{}'")
    ensure_column(conn, "ledger_entries", "is_released_direct", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "ledger_entries", "vas_ex_tax", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "vas_tax", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "country", "TEXT")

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
            allowed_categories_json TEXT NOT NULL DEFAULT '[]',
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            effective_to TEXT,
            effective_to_raw TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS campaign_budget_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            amount TEXT NOT NULL,
            delta_orders INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            UNIQUE(campaign_id, order_id, event_type)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_camp_events ON campaign_budget_events(campaign_id, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT,
            expires_at TEXT,
            expires_at_raw TEXT,
            recorded_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS contracts (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id TEXT NOT NULL UNIQUE,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            effective_to TEXT,
            effective_to_raw TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id, target_type, effective_from, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_refunds (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            line_refunds_json TEXT NOT NULL DEFAULT '[]',
            refund_items_amount TEXT NOT NULL DEFAULT '0',
            refund_delivery_amount TEXT NOT NULL DEFAULT '0',
            refund_tax_amount TEXT NOT NULL DEFAULT '0',
            total_refund_to_customer TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            status TEXT NOT NULL,
            refunded_at TEXT NOT NULL,
            refunded_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            gmv_reversed TEXT NOT NULL DEFAULT '0',
            tax_reversed_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_refund_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            refund_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            applied INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, applied)"
    )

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
            recorded_at TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            freeze_amount TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT NOT NULL DEFAULT '1',
            opened_at TEXT NOT NULL,
            opened_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            resolve_event_id TEXT,
            resolved_at TEXT,
            resolved_recorded_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, status)"
    )

    conn.execute(
        """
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
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS debt_clawbacks (
            clawback_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            recovered_amount TEXT NOT NULL,
            remaining_debt TEXT NOT NULL,
            recorded_at TEXT NOT NULL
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
            adjusted_merchants_count INTEGER NOT NULL,
            adjustments_json TEXT NOT NULL
        )
        """
    )

    # ==================== Round 3 在线非破坏性增量加列与新表 ====================
    ensure_column(conn, "orders", "settlement_merchant_id", "TEXT")
    ensure_column(conn, "orders", "settlement_agent_id", "TEXT")
    ensure_column(conn, "orders", "transfer_recorded_at", "TEXT")

    ensure_column(conn, "ledger_entries", "natural_period", "TEXT")
    ensure_column(conn, "ledger_entries", "rebate_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "rebate_year", "INTEGER")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fx_rates (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            base_currency TEXT NOT NULL,
            quote_currency TEXT NOT NULL,
            rate TEXT NOT NULL,
            spread_bps INTEGER NOT NULL DEFAULT 0,
            effective_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fx_pair_date ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_transfers (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            old_merchant_id TEXT NOT NULL,
            old_agent_id TEXT NOT NULL,
            new_merchant_id TEXT NOT NULL,
            new_agent_id TEXT NOT NULL,
            transfer_mode TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_store_transfers ON store_transfers(store_id, effective_from, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS withdrawals (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            withdrawal_id TEXT NOT NULL UNIQUE,
            entity_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            payout_currency TEXT NOT NULL,
            payout_amount TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            requested_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            reconciled_recorded_at TEXT,
            returned_recorded_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, currency, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_withdrawals_payout ON withdrawals(entity_id, payout_currency, status)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_statement_batches (
            batch_id TEXT PRIMARY KEY,
            recorded_at TEXT NOT NULL,
            results_json TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_statements (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_txn_id TEXT NOT NULL UNIQUE,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL DEFAULT '0',
            paid_at TEXT NOT NULL,
            paid_at_raw TEXT NOT NULL,
            requested_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bank_stmt_unmatched ON bank_statements(entity_id, currency, status)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            returned_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            closed_at_raw TEXT NOT NULL,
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
            adjustments_json TEXT NOT NULL
        )
        """
    )
