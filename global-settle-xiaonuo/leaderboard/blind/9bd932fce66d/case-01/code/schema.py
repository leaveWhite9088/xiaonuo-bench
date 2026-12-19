# -*- coding: utf-8 -*-
"""非破坏性数据库表结构初始化与多轮在线平滑迁移引擎（Round 3 终局：Schema v3）。

设计原则：
1. 严禁在初始化或升级阶段执行 DROP TABLE / DELETE 清空已有业务数据。
2. 所有建表语句使用 CREATE TABLE IF NOT EXISTS，所有索引使用 CREATE INDEX IF NOT EXISTS。
3. 针对 Round 1 / Round 2 老库升级，通过 ensure_columns() 检查 PRAGMA table_info 后幂等执行
   ALTER TABLE ADD COLUMN，完整保留全部历史业务数据并支持跨轮无损演进。
"""
from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 3


def ensure_columns(conn: sqlite3.Connection, table: str, columns: list[tuple[str, str]]) -> None:
    """在线幂等为已有表补充新列（用于 Round 1 -> Round 2 -> Round 3 平滑迁移）。"""
    existing = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    for col_name, col_def in columns:
        if col_name not in existing:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {col_name} {col_def}')


def init_or_migrate_schema(conn: sqlite3.Connection) -> None:
    """幂等初始化并平滑升级当前数据库表结构与索引。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )

    # -------------------- Round 1 核心表 --------------------
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS org_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_from, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_changes_parent ON org_changes(parent_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_status_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_status_lookup ON store_status_events(store_id, effective_from, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rider_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_profiles_lookup ON rider_profiles(rider_id, effective_from, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_profiles_agent ON rider_profiles(agent_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_country_eff ON rules(country, effective_from, published_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_currency ON rules(settlement_currency)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT '',
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            lines_json TEXT NOT NULL,
            tax_charged TEXT,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_pricing_json TEXT NOT NULL,
            customer_paid TEXT NOT NULL,
            fx_rate TEXT,
            ordered_at TEXT NOT NULL,
            ordered_at_raw TEXT NOT NULL,
            created_recorded_at TEXT NOT NULL,
            created_recorded_at_raw TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'CREATED',
            funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
            settled_event_id TEXT,
            settled_at TEXT,
            settled_at_raw TEXT,
            settled_recorded_at TEXT,
            settled_recorded_at_raw TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            settlement_currency TEXT,
            currency_decimals INTEGER,
            fx_rate_used TEXT,
            rule_id_used TEXT,
            merchant_id_at_occurrence TEXT,
            agent_id_at_occurrence TEXT,
            rider_id_at_occurrence TEXT,
            goods_net_settled TEXT NOT NULL DEFAULT '0',
            period TEXT,
            release_eligible_at TEXT,
            release_id TEXT,
            released_at TEXT,
            released_recorded_at TEXT,
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            splits_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    # Round 2 + Round 3 在线非破坏性加列
    ensure_columns(
        conn,
        "orders",
        [
            ("contract_id_used", "TEXT"),
            ("resolved_coupons_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("line_settlement_json", "TEXT"),
            ("pending_splits_json", "TEXT"),
            ("commission_base_settled", "TEXT"),
            ("platform_comm_settled", "TEXT"),
            ("agent_comm_settled", "TEXT"),
            ("platform_coupon_settled", "TEXT NOT NULL DEFAULT '0'"),
            ("agent_coupon_settled", "TEXT NOT NULL DEFAULT '0'"),
            ("merchant_coupon_settled", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_total", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_goods_net", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_comm_base", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_platform_comm", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_agent_comm", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_platform_coupon", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_agent_coupon", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_tax", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_delivery", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_aborted_delivery", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_rider_clawback", "TEXT NOT NULL DEFAULT '0'"),
            ("refunded_lines_json", "TEXT NOT NULL DEFAULT '{}'"),
            # Round 3: ASSUME_LIABILITIES 过户承接在途待结算款归属商家
            ("pending_owner_merchant_id", "TEXT"),
        ],
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, release_eligible_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id_at_occurrence, period, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merchant_pending ON orders(merchant_id_at_occurrence, settlement_currency, funds_stage, release_eligible_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_pending_owner ON orders(pending_owner_merchant_id, settlement_currency, funds_stage, release_eligible_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_order_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            event_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(order_id, event_type)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_order_events_lookup ON pending_order_events(order_id, consumed)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            period TEXT NOT NULL,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            store_id TEXT NOT NULL,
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
            occurred_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT ''
        )
        """
    )
    ensure_columns(
        conn,
        "ledger_entries",
        [
            ("tax_breakdown_delta_json", "TEXT NOT NULL DEFAULT '{}'"),
        ],
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_order_rec ON ledger_entries(order_id, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_period_country ON ledger_entries(period, country)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_merchant_period ON ledger_entries(merchant_id, period, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_rider_rec ON ledger_entries(rider_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_agent_rec ON ledger_entries(agent_id, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_movements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            pool TEXT NOT NULL,
            delta TEXT NOT NULL,
            ref_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_acct_mov_entity_ccy_rec ON account_movements(entity_id, currency, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_balances (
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
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT,
            release_until TEXT NOT NULL,
            release_until_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    # -------------------- Round 2 表 --------------------
    conn.execute(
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
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            delta TEXT NOT NULL,
            order_delta INTEGER NOT NULL DEFAULT 0,
            ref_type TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_events_lookup ON campaign_budget_events(campaign_id, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT NOT NULL DEFAULT '',
            expires_at TEXT,
            expires_at_raw TEXT,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            used_at TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_coupons_campaign ON coupons(campaign_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS contract_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id TEXT NOT NULL UNIQUE,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT,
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_refunds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            line_refunds_json TEXT NOT NULL DEFAULT '[]',
            refund_items_amount TEXT,
            refund_delivery_amount TEXT NOT NULL DEFAULT '0',
            refund_tax_amount TEXT,
            total_refund_to_customer TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            status TEXT NOT NULL DEFAULT 'APPLIED',
            splits_delta_json TEXT NOT NULL DEFAULT '{}',
            tax_breakdown_delta_json TEXT NOT NULL DEFAULT '{}',
            refunded_at TEXT NOT NULL,
            refunded_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_order_refunds_order ON order_refunds(order_id, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS pending_refund_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, consumed)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS delivery_adjustments (
            adjustment_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            extra_rider_payout TEXT NOT NULL,
            platform_share_ratio TEXT NOT NULL,
            agent_share_ratio TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT,
            merchant_id TEXT NOT NULL,
            agent_id TEXT,
            country TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            freeze_amount TEXT NOT NULL,
            current_frozen_amount TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'OPEN',
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT,
            opened_at TEXT NOT NULL,
            opened_at_raw TEXT NOT NULL,
            opened_recorded_at TEXT NOT NULL,
            opened_recorded_at_raw TEXT NOT NULL,
            resolved_event_id TEXT,
            resolved_at TEXT,
            resolved_at_raw TEXT,
            resolved_recorded_at TEXT,
            resolved_recorded_at_raw TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, status)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS value_added_charges (
            charge_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            agent_id TEXT,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            service_type TEXT NOT NULL,
            amount_ex_tax TEXT NOT NULL,
            tax_rate TEXT NOT NULL,
            tax_amount TEXT NOT NULL,
            total_charged TEXT NOT NULL,
            debt_incurred TEXT NOT NULL DEFAULT '0',
            period TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON value_added_charges(merchant_id, period, currency, recorded_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS debt_clawbacks (
            clawback_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            recovered_amount TEXT NOT NULL,
            remaining_debt TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bracket_settlements (
            settlement_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            adjusted_merchants_count INTEGER NOT NULL DEFAULT 0,
            adjustments_json TEXT NOT NULL DEFAULT '[]',
            settled_at TEXT NOT NULL,
            settled_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bracket_merchant_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            settlement_id TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            period TEXT NOT NULL,
            currency TEXT NOT NULL,
            delta_merchant_net TEXT NOT NULL,
            delta_platform_net TEXT NOT NULL,
            delta_agent_net TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_brk_adj_lookup ON bracket_merchant_adjustments(merchant_id, period, currency)")

    # -------------------- Round 3 新增表 --------------------

    # 24. 官方多币种牌价与换汇点差表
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
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fx_rates_lookup ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)")

    # 25. 门店双模式并购过户记录表（CLEAN_CUTOFF vs ASSUME_LIABILITIES）
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_transfers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            old_merchant_id TEXT,
            old_agent_id TEXT,
            new_merchant_id TEXT NOT NULL,
            new_agent_id TEXT,
            transfer_mode TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from)")

    # 26. 多主体账户提现申请表
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS withdrawals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            withdrawal_id TEXT NOT NULL UNIQUE,
            entity_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            payout_currency TEXT NOT NULL,
            payout_decimals INTEGER NOT NULL DEFAULT 2,
            payout_amount TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            spread_bps_used INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING',
            bank_txn_id TEXT,
            requested_at TEXT NOT NULL,
            requested_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            reconciled_at TEXT,
            reconciled_recorded_at TEXT,
            return_id TEXT,
            return_fee TEXT,
            returned_at TEXT,
            returned_recorded_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_withdrawals_entity_payout ON withdrawals(entity_id, payout_currency, status, requested_at)")

    # 27. 银行水单对账记录表（含 UNMATCHED 乱序待补偿池）
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_statements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_txn_id TEXT NOT NULL UNIQUE,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL DEFAULT '0',
            paid_at TEXT NOT NULL,
            paid_at_raw TEXT NOT NULL,
            requested_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            matched_recorded_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bank_stmt_unmatched ON bank_statements(entity_id, currency, status)")

    # 28. 银行退汇冲正记录表
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            principal_returned TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            returned_at TEXT NOT NULL,
            returned_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )

    # 29. 会计期间封账锁表
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            closed_at_raw TEXT NOT NULL,
            entry_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (country, period)
        )
        """
    )

    # 30. 年度返点与佣金追溯重算批次表
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rebate_recalculations (
            recalc_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            resolved_period TEXT NOT NULL,
            adjustments_json TEXT NOT NULL DEFAULT '[]',
            recalculated_at TEXT NOT NULL,
            recalculated_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )

    # 31. 商家年度追溯已落账调整明细表（保障跨期重算幂等与规则变更增量求差）
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rebate_merchant_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recalc_id TEXT NOT NULL,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            delta_merchant_net TEXT NOT NULL,
            delta_platform_net TEXT NOT NULL,
            delta_agent_net TEXT NOT NULL,
            resolved_period TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rebate_adj_lookup ON rebate_merchant_adjustments(country, year, merchant_id, currency)")

    conn.execute(
        "INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
