# -*- coding: utf-8 -*-
"""SQLite 数据库 Schema 初始化与非破坏性在线迁移模块（支持 Round 1 → Round 2 → Round 3 平滑升级）。"""
from __future__ import annotations

import sqlite3


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """检查表现有列，仅对缺失列执行 ALTER TABLE ADD COLUMN，严禁删表或清库。"""
    existing = {row["name"] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    for col_name, col_def in columns.items():
        if col_name not in existing:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col_name}" {col_def}')


def init_and_migrate(conn: sqlite3.Connection) -> None:
    """幂等初始化所有表结构与索引，并支持跨轮次平滑升级。"""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS org_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_node_eff ON org_versions(node_id, effective_from, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_parent ON org_versions(parent_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS store_status_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_status_eff ON store_status_events(store_id, effective_from, recorded_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS rider_versions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_eff ON rider_versions(rider_id, effective_from, recorded_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS rules (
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
            category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
            settlement_delay_days INTEGER NOT NULL DEFAULT 0,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
            ext_config_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from, published_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT NOT NULL UNIQUE,
            channel TEXT NOT NULL,
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            lines_json TEXT NOT NULL,
            tax_charged TEXT,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_pricing_json TEXT NOT NULL,
            customer_paid TEXT NOT NULL,
            fx_rate TEXT,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            ordered_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL DEFAULT 'CREATED',
            rule_id_used TEXT,
            merchant_id_at_occurrence TEXT,
            agent_id_at_occurrence TEXT,
            occurred_at TEXT,
            settlement_delay_days INTEGER NOT NULL DEFAULT 0,
            item_net_gmv TEXT NOT NULL DEFAULT '0',
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            splits_json TEXT NOT NULL DEFAULT '{}',
            release_id TEXT,
            released_at TEXT,
            release_recorded_at TEXT
        )
    """)
    # Round 2 在线平滑扩列（保留 Round 1 已有订单数据）
    _ensure_columns(conn, "orders", {
        "coupon_discount_total": "TEXT NOT NULL DEFAULT '0'",
        "coupon_platform_share": "TEXT NOT NULL DEFAULT '0'",
        "coupon_agent_share": "TEXT NOT NULL DEFAULT '0'",
        "coupon_merchant_share": "TEXT NOT NULL DEFAULT '0'",
        "commission_base_gmv": "TEXT NOT NULL DEFAULT '0'",
        "commission_platform_charged": "TEXT NOT NULL DEFAULT '0'",
        "commission_agent_charged": "TEXT NOT NULL DEFAULT '0'",
        "refunded_items_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_delivery_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_tax_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_customer_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_platform_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_agent_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_rider_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_merchant_total": "TEXT NOT NULL DEFAULT '0'",
        "refunded_effective_gmv": "TEXT NOT NULL DEFAULT '0'",
        "line_refunded_json": "TEXT NOT NULL DEFAULT '{}'",
        "settled_splits_json": "TEXT NOT NULL DEFAULT '{}'",
        "merchant_id_liability": "TEXT",
        "agent_id_liability": "TEXT",
    })
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_country_stage ON orders(country, funds_stage, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merchant_occurred ON orders(merchant_id_at_occurrence, status, occurred_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_events (
            event_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL,
            response_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events(order_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_order_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            processed INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_events_order ON pending_order_events(order_id, processed, id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS ledger_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT NOT NULL UNIQUE,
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
            recorded_at TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT ''
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency, recorded_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL DEFAULT 0
        )
    """)

    # -------------------- Round 2 新增表 --------------------
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaigns (
            campaign_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            budget_cap TEXT NOT NULL,
            budget_used TEXT NOT NULL DEFAULT '0',
            platform_ratio TEXT NOT NULL,
            agent_ratio TEXT NOT NULL,
            merchant_ratio TEXT NOT NULL,
            min_order_amount TEXT NOT NULL DEFAULT '0',
            allowed_categories_json TEXT NOT NULL DEFAULT '[]',
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            recorded_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_usages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            amount_used TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'USED',
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage ON campaign_usages(campaign_id, status, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage_ord ON campaign_usages(order_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT,
            expires_at TEXT,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            recorded_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS contract_overrides (
            contract_id TEXT PRIMARY KEY,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contract_target ON contract_overrides(target_type, target_id, effective_from)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_refunds (
            refund_id TEXT PRIMARY KEY,
            event_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            line_refunds_json TEXT NOT NULL DEFAULT '[]',
            refund_items_amount TEXT,
            refund_delivery_amount TEXT NOT NULL DEFAULT '0',
            refund_tax_amount TEXT,
            total_refund_to_customer TEXT NOT NULL,
            commission_p_reversed TEXT NOT NULL DEFAULT '0',
            commission_a_reversed TEXT NOT NULL DEFAULT '0',
            status TEXT NOT NULL,
            refunded_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            response_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, recorded_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_refunds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            processed INTEGER NOT NULL DEFAULT 0
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refunds(order_id, processed, id)")

    conn.execute("""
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
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT,
            merchant_id TEXT NOT NULL,
            agent_id TEXT,
            currency TEXT NOT NULL,
            freeze_amount TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT NOT NULL DEFAULT '1',
            opened_at TEXT NOT NULL,
            resolved_at TEXT,
            recorded_at TEXT NOT NULL,
            resolve_recorded_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, status)")

    conn.execute("""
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
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vas_merchant ON value_added_charges(merchant_id, currency, occurred_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS debt_clawbacks (
            clawback_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            recovered_amount TEXT NOT NULL,
            remaining_debt TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS bracket_settlements (
            settlement_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            settled_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            response_json TEXT NOT NULL
        )
    """)

    # -------------------- Round 3 新增表 --------------------
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fx_rates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            base_currency TEXT NOT NULL,
            quote_currency TEXT NOT NULL,
            rate TEXT NOT NULL,
            spread_bps INTEGER NOT NULL DEFAULT 0,
            effective_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fx_pair_date ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)")

    conn.execute("""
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
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_transfers ON store_transfers(store_id, effective_from)")

    conn.execute("""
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
            returned_at TEXT,
            return_fee TEXT NOT NULL DEFAULT '0'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wd_entity ON withdrawals(entity_id, currency, status)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS bank_statements (
            bank_txn_id TEXT PRIMARY KEY,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL DEFAULT '0',
            paid_at TEXT NOT NULL,
            withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bs_status ON bank_statements(entity_id, currency, status)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            returned_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            entry_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (country, period)
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS rebate_recalculations (
            recalc_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            resolved_period TEXT NOT NULL,
            recalculated_at TEXT NOT NULL,
            response_json TEXT NOT NULL
        )
    """)
