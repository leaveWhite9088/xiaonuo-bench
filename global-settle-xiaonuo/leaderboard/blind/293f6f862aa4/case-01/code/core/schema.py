# -*- coding: utf-8 -*-
"""非破坏性 SQLite 在线平滑迁移引擎（支持 Round 1 → Round 2 → Round 3 无损增量演进与跨轮老数据回填）。"""
from __future__ import annotations

from db import TrackedConnection


def _existing_columns(conn: TrackedConnection, table_name: str) -> set[str]:
    rows = conn.raw_execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return {str(r["name"]) for r in rows}


def ensure_table(
    conn: TrackedConnection,
    table_name: str,
    create_sql: str,
    extra_columns: dict[str, str] | None = None,
    indexes: list[str] | None = None,
) -> None:
    """幂等创建表，并通过 PRAGMA table_info + ALTER TABLE ADD COLUMN 在线无损补齐新增列。"""
    conn.raw_execute(create_sql)
    if extra_columns:
        existing = _existing_columns(conn, table_name)
        for col_name, col_ddl in extra_columns.items():
            if col_name not in existing:
                conn.raw_execute(f'ALTER TABLE "{table_name}" ADD COLUMN "{col_name}" {col_ddl}')
    if indexes:
        for idx_sql in indexes:
            conn.raw_execute(idx_sql)


def migrate_schema(conn: TrackedConnection) -> None:
    """启动阶段在线平滑迁移所有业务表与索引（严禁 DROP TABLE 清空已有线上数据）。"""
    ensure_table(
        conn,
        "schema_migrations",
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            description TEXT NOT NULL
        )
        """,
    )

    # 1. 组织架构变更双时间线历史表
    ensure_table(
        conn,
        "org_changes",
        """
        CREATE TABLE IF NOT EXISTS org_changes (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_org_changes_node_ts ON org_changes(node_id, effective_from_ts DESC, recorded_at_ts DESC, seq DESC)",
            "CREATE INDEX IF NOT EXISTS idx_org_changes_rec_ts ON org_changes(recorded_at_ts)",
        ],
    )

    # 2. 门店营业状态变更历史表
    ensure_table(
        conn,
        "store_status_events",
        """
        CREATE TABLE IF NOT EXISTS store_status_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            effective_from_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_store_status_lookup ON store_status_events(store_id, effective_from_ts DESC, recorded_at_ts DESC, seq DESC)",
        ],
    )

    # 3. 骑手档案双时间线版本表
    ensure_table(
        conn,
        "rider_versions",
        """
        CREATE TABLE IF NOT EXISTS rider_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_rider_lookup ON rider_versions(rider_id, effective_from_ts DESC, recorded_at_ts DESC, seq DESC)",
            "CREATE INDEX IF NOT EXISTS idx_rider_agent ON rider_versions(agent_id)",
        ],
    )

    # 4. 国家清结算规则表
    ensure_table(
        conn,
        "settlement_rules",
        """
        CREATE TABLE IF NOT EXISTS settlement_rules (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT NOT NULL UNIQUE,
            country TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_ts INTEGER NOT NULL,
            effective_to TEXT,
            effective_to_ts INTEGER,
            published_at TEXT NOT NULL,
            published_at_ts INTEGER NOT NULL,
            tax_mode TEXT NOT NULL,
            default_tax_rate TEXT NOT NULL,
            category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
            settlement_delay_days INTEGER NOT NULL DEFAULT 0,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
            ext_config_json TEXT NOT NULL DEFAULT '{}',
            raw_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_rules_country_eff ON settlement_rules(country, effective_from_ts, published_at_ts DESC, seq DESC)",
            "CREATE INDEX IF NOT EXISTS idx_rules_currency ON settlement_rules(settlement_currency)",
        ],
    )

    # 5. 订单主表
    ensure_table(
        conn,
        "orders",
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT NOT NULL UNIQUE,
            channel TEXT NOT NULL,
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT,
            currency_decimals INTEGER,
            fx_rate TEXT,
            fx_rate_used TEXT,
            rule_id_used TEXT,
            settlement_delay_days INTEGER,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            tax_charged TEXT,
            customer_paid_raw TEXT NOT NULL,
            delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
            coupons_json TEXT NOT NULL DEFAULT '[]',
            create_payload_json TEXT NOT NULL,
            ordered_at TEXT NOT NULL,
            ordered_at_ts INTEGER NOT NULL,
            created_recorded_at TEXT NOT NULL,
            created_recorded_at_ts INTEGER NOT NULL,
            occurred_at TEXT,
            occurred_at_ts INTEGER,
            period TEXT,
            settled_recorded_at TEXT,
            settled_recorded_at_ts INTEGER,
            settle_event_id TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            merchant_id_occ TEXT,
            agent_id_occ TEXT,
            hq_id_occ TEXT,
            item_ex_tax_settled TEXT NOT NULL DEFAULT '0',
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            net_splits_json TEXT NOT NULL DEFAULT '{}',
            pending_entity_amounts_json TEXT NOT NULL DEFAULT '{}',
            release_due_ts INTEGER,
            released_at TEXT,
            released_at_ts INTEGER,
            release_id TEXT,
            coupon_usage_json TEXT NOT NULL DEFAULT '[]',
            initial_settlement_json TEXT NOT NULL DEFAULT '{}',
            refund_progress_json TEXT NOT NULL DEFAULT '{}',
            comm_base_net TEXT NOT NULL DEFAULT '0',
            platform_comm_net TEXT NOT NULL DEFAULT '0',
            agent_comm_net TEXT NOT NULL DEFAULT '0',
            contract_id_used TEXT
        )
        """,
        extra_columns={
            "period": "TEXT",
            "hq_id_occ": "TEXT",
            "pending_entity_amounts_json": "TEXT NOT NULL DEFAULT '{}'",
            "coupon_usage_json": "TEXT NOT NULL DEFAULT '[]'",
            "initial_settlement_json": "TEXT NOT NULL DEFAULT '{}'",
            "refund_progress_json": "TEXT NOT NULL DEFAULT '{}'",
            "comm_base_net": "TEXT NOT NULL DEFAULT '0'",
            "platform_comm_net": "TEXT NOT NULL DEFAULT '0'",
            "agent_comm_net": "TEXT NOT NULL DEFAULT '0'",
            "contract_id_used": "TEXT",
        },
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id, status)",
            "CREATE INDEX IF NOT EXISTS idx_orders_merch_period ON orders(merchant_id_occ, period, status)",
            "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, release_due_ts)",
            "CREATE INDEX IF NOT EXISTS idx_orders_rider ON orders(rider_id, status, period)",
            "CREATE INDEX IF NOT EXISTS idx_orders_country_occ ON orders(country, status, occurred_at_ts)",
        ],
    )

    # 6. 订单明细行表
    ensure_table(
        conn,
        "order_lines",
        """
        CREATE TABLE IF NOT EXISTS order_lines (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            line_idx INTEGER NOT NULL,
            line_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            category TEXT NOT NULL,
            unit_price TEXT NOT NULL,
            qty INTEGER NOT NULL,
            UNIQUE(order_id, line_id)
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_order_lines_order ON order_lines(order_id, line_idx)",
        ],
    )

    # 7. 乱序先到事件暂存表 + 双时间线乱序审计日志
    ensure_table(
        conn,
        "pending_order_events",
        """
        CREATE TABLE IF NOT EXISTS pending_order_events (
            order_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            event_id TEXT NOT NULL UNIQUE,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "out_of_order_log",
        """
        CREATE TABLE IF NOT EXISTS out_of_order_log (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            ooo_key TEXT NOT NULL UNIQUE,
            event_type TEXT NOT NULL,
            target_id TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            resolved_at_ts INTEGER
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_ooo_asof ON out_of_order_log(recorded_at_ts, resolved_at_ts)",
        ],
    )

    # 8. 订单状态快照时间线表
    ensure_table(
        conn,
        "order_state_events",
        """
        CREATE TABLE IF NOT EXISTS order_state_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            settlement_currency TEXT,
            currency_decimals INTEGER,
            fx_rate_used TEXT,
            rule_id_used TEXT,
            merchant_id_occ TEXT,
            agent_id_occ TEXT,
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_order_state_asof ON order_state_events(order_id, recorded_at_ts DESC, seq DESC)",
        ],
    )

    # 9. 全局幂等事件去重注册表
    ensure_table(
        conn,
        "processed_events",
        """
        CREATE TABLE IF NOT EXISTS processed_events (
            scope TEXT NOT NULL,
            event_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            response_json TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            PRIMARY KEY (scope, event_id)
        )
        """,
    )

    # 10. 五方守恒总账分录表（Round 3 无损扩展 country 列以支撑国家会计期间封账）
    ensure_table(
        conn,
        "ledger_entries",
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT UNIQUE,
            order_id TEXT NOT NULL,
            entry_type TEXT NOT NULL,
            country TEXT,
            period TEXT NOT NULL,
            currency TEXT NOT NULL,
            decimals INTEGER NOT NULL,
            store_id TEXT,
            merchant_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            rider_id TEXT NOT NULL,
            merchant_delta TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            tax_delta TEXT NOT NULL,
            customer_cash_delta TEXT NOT NULL,
            tax_breakdown_delta_json TEXT NOT NULL DEFAULT '{}',
            occurred_at TEXT NOT NULL,
            occurred_at_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            explanation TEXT NOT NULL DEFAULT ''
        )
        """,
        extra_columns={
            "store_id": "TEXT",
            "tax_breakdown_delta_json": "TEXT NOT NULL DEFAULT '{}'",
            "country": "TEXT",
        },
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_ledger_order_asof ON ledger_entries(order_id, recorded_at_ts, seq)",
            "CREATE INDEX IF NOT EXISTS idx_ledger_merch_period ON ledger_entries(merchant_id, period, currency)",
            "CREATE INDEX IF NOT EXISTS idx_ledger_agent_period ON ledger_entries(agent_id, period, currency)",
            "CREATE INDEX IF NOT EXISTS idx_ledger_rider_period ON ledger_entries(rider_id, period, currency)",
            "CREATE INDEX IF NOT EXISTS idx_ledger_store_period ON ledger_entries(store_id, period)",
            "CREATE INDEX IF NOT EXISTS idx_ledger_country_period ON ledger_entries(country, period, recorded_at_ts)",
        ],
    )

    # 11. 实体多资金池实时物化表 + 双时间线变动流水表
    ensure_table(
        conn,
        "accounts",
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
    )

    ensure_table(
        conn,
        "account_events",
        """
        CREATE TABLE IF NOT EXISTS account_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            ref_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            pending_delta TEXT NOT NULL DEFAULT '0',
            settled_delta TEXT NOT NULL DEFAULT '0',
            frozen_delta TEXT NOT NULL DEFAULT '0',
            debt_delta TEXT NOT NULL DEFAULT '0',
            withdrawn_delta TEXT NOT NULL DEFAULT '0',
            pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_account_events_asof ON account_events(entity_id, currency, recorded_at_ts, seq)",
        ],
    )

    # 12. 结算批次释放记录表
    ensure_table(
        conn,
        "settlement_releases",
        """
        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            release_until_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            released_orders_count INTEGER NOT NULL
        )
        """,
    )

    # ==================== Round 2 领域表 ====================
    ensure_table(
        conn,
        "campaigns",
        """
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
            effective_from_ts INTEGER NOT NULL,
            effective_to TEXT,
            effective_to_ts INTEGER,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "campaign_versions",
        """
        CREATE TABLE IF NOT EXISTS campaign_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            budget_cap TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_camp_ver_asof ON campaign_versions(campaign_id, recorded_at_ts DESC, seq DESC)",
        ],
    )

    ensure_table(
        conn,
        "campaign_usage_events",
        """
        CREATE TABLE IF NOT EXISTS campaign_usage_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            budget_delta TEXT NOT NULL,
            orders_delta INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_camp_usage_asof ON campaign_usage_events(campaign_id, recorded_at_ts, seq)",
        ],
    )

    ensure_table(
        conn,
        "bound_coupons",
        """
        CREATE TABLE IF NOT EXISTS bound_coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            expires_at TEXT,
            expires_at_ts INTEGER,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_bound_coupons_camp ON bound_coupons(campaign_id)",
        ],
    )

    ensure_table(
        conn,
        "contract_overrides",
        """
        CREATE TABLE IF NOT EXISTS contract_overrides (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id TEXT NOT NULL UNIQUE,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL,
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_from_ts INTEGER NOT NULL,
            effective_to TEXT,
            effective_to_ts INTEGER,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from_ts, recorded_at_ts DESC, seq DESC)",
        ],
    )

    ensure_table(
        conn,
        "order_refunds",
        """
        CREATE TABLE IF NOT EXISTS order_refunds (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            total_refund_to_customer TEXT NOT NULL,
            total_refund_ccy TEXT NOT NULL,
            status TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            refunded_at TEXT NOT NULL,
            refunded_at_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_order_refunds_order ON order_refunds(order_id, recorded_at_ts, seq)",
        ],
    )

    ensure_table(
        conn,
        "pending_refund_events",
        """
        CREATE TABLE IF NOT EXISTS pending_refund_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, seq ASC)",
        ],
    )

    ensure_table(
        conn,
        "delivery_adjustments",
        """
        CREATE TABLE IF NOT EXISTS delivery_adjustments (
            adjustment_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            extra_rider_payout TEXT NOT NULL,
            platform_share_ratio TEXT NOT NULL,
            agent_share_ratio TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            occurred_at TEXT NOT NULL,
            occurred_at_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "disputes",
        """
        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            decimals INTEGER NOT NULL,
            status TEXT NOT NULL,
            verdict TEXT,
            initial_freeze_amount TEXT NOT NULL,
            frozen_amount TEXT NOT NULL,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT,
            reason TEXT NOT NULL DEFAULT '',
            opened_at TEXT NOT NULL,
            opened_at_ts INTEGER NOT NULL,
            opened_recorded_at TEXT NOT NULL,
            opened_recorded_at_ts INTEGER NOT NULL,
            resolve_event_id TEXT,
            resolved_at TEXT,
            resolved_at_ts INTEGER,
            resolved_recorded_at TEXT,
            resolved_recorded_at_ts INTEGER
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id)",
        ],
    )

    ensure_table(
        conn,
        "value_added_charges",
        """
        CREATE TABLE IF NOT EXISTS value_added_charges (
            charge_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            decimals INTEGER NOT NULL,
            service_type TEXT NOT NULL,
            amount_ex_tax TEXT NOT NULL,
            tax_rate TEXT NOT NULL,
            tax_amount TEXT NOT NULL,
            total_charged TEXT NOT NULL,
            debt_incurred TEXT NOT NULL,
            period TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_vas_merch_period ON value_added_charges(merchant_id, period, currency, recorded_at_ts)",
        ],
    )

    ensure_table(
        conn,
        "debt_clawbacks",
        """
        CREATE TABLE IF NOT EXISTS debt_clawbacks (
            clawback_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            recovered_amount TEXT NOT NULL,
            remaining_debt TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "bracket_settlements",
        """
        CREATE TABLE IF NOT EXISTS bracket_settlements (
            settlement_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            settled_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            response_json TEXT NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "merchant_period_adjustments",
        """
        CREATE TABLE IF NOT EXISTS merchant_period_adjustments (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            settlement_id TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            period TEXT NOT NULL,
            currency TEXT NOT NULL,
            delta_merchant_net TEXT NOT NULL,
            delta_platform_net TEXT NOT NULL,
            delta_agent_net TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_mpa_lookup ON merchant_period_adjustments(merchant_id, period, currency)",
        ],
    )

    # ==================== Round 3 新增全球司库、并购与封账表 ====================

    # 21. 多币种官方牌价与点差双时间线表
    ensure_table(
        conn,
        "fx_rates",
        """
        CREATE TABLE IF NOT EXISTS fx_rates (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            base_currency TEXT NOT NULL,
            quote_currency TEXT NOT NULL,
            rate TEXT NOT NULL,
            spread_bps INTEGER NOT NULL DEFAULT 0,
            effective_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_fx_lookup ON fx_rates(base_currency, quote_currency, effective_date DESC, recorded_at_ts DESC, seq DESC)",
        ],
    )

    # 22. 门店双模式并购过户表
    ensure_table(
        conn,
        "store_transfers",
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
            effective_from_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from_ts ASC, seq ASC)",
        ],
    )

    # 23. 提现单与状态时间线表
    ensure_table(
        conn,
        "withdrawals",
        """
        CREATE TABLE IF NOT EXISTS withdrawals (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            withdrawal_id TEXT NOT NULL UNIQUE,
            entity_id TEXT NOT NULL,
            country TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            payout_currency TEXT NOT NULL,
            payout_decimals INTEGER NOT NULL,
            payout_amount TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL,
            spread_bps_used INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            requested_at_ts INTEGER NOT NULL,
            requested_recorded_at TEXT NOT NULL,
            requested_recorded_at_ts INTEGER NOT NULL,
            reconciled_recorded_at_ts INTEGER,
            returned_recorded_at_ts INTEGER,
            bank_txn_id TEXT
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_wd_entity_status ON withdrawals(entity_id, payout_currency, status, requested_at_ts ASC, withdrawal_id ASC)",
        ],
    )

    # 24. 银行水单对账批次与明细表 + 退汇表
    ensure_table(
        conn,
        "bank_statement_batches",
        """
        CREATE TABLE IF NOT EXISTS bank_statement_batches (
            batch_id TEXT PRIMARY KEY,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            response_json TEXT NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "bank_statements",
        """
        CREATE TABLE IF NOT EXISTS bank_statements (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_txn_id TEXT NOT NULL UNIQUE,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            decimals INTEGER NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL,
            total_debit TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            paid_at_ts INTEGER NOT NULL,
            requested_wids_json TEXT,
            matched_wids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL,
            matched_recorded_at_ts INTEGER
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_bs_unmatched ON bank_statements(entity_id, currency, status, seq ASC)",
        ],
    )

    ensure_table(
        conn,
        "bank_returns",
        """
        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            returned_at TEXT NOT NULL,
            returned_at_ts INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
    )

    # 25. 会计期间封账表 & 年度返点追溯重算表
    ensure_table(
        conn,
        "closed_periods",
        """
        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            closed_at_ts INTEGER NOT NULL,
            entry_count_at_close INTEGER NOT NULL,
            PRIMARY KEY (country, period)
        )
        """,
    )

    ensure_table(
        conn,
        "rebate_recalculations",
        """
        CREATE TABLE IF NOT EXISTS rebate_recalculations (
            recalc_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            resolved_period TEXT NOT NULL,
            recalculated_at TEXT NOT NULL,
            recalculated_at_ts INTEGER NOT NULL,
            response_json TEXT NOT NULL
        )
        """,
    )

    ensure_table(
        conn,
        "annual_recalc_adjustments",
        """
        CREATE TABLE IF NOT EXISTS annual_recalc_adjustments (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            recalc_id TEXT NOT NULL,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            delta_merchant_net TEXT NOT NULL,
            delta_platform_net TEXT NOT NULL,
            delta_agent_net TEXT NOT NULL,
            recorded_at_ts INTEGER NOT NULL
        )
        """,
        indexes=[
            "CREATE INDEX IF NOT EXISTS idx_ara_lookup ON annual_recalc_adjustments(country, year, merchant_id, currency)",
        ],
    )

    # ==================== 跨轮老数据无损在线回填 ====================
    r2_migrated = conn.raw_execute("SELECT 1 FROM schema_migrations WHERE version = 'R2_001'").fetchone()
    if r2_migrated is None:
        conn.raw_execute(
            """
            UPDATE ledger_entries
            SET store_id = (SELECT o.store_id FROM orders o WHERE o.order_id = ledger_entries.order_id)
            WHERE store_id IS NULL
            """
        )
        conn.raw_execute(
            """
            UPDATE ledger_entries
            SET tax_breakdown_delta_json = COALESCE(
                (SELECT o.tax_breakdown_json FROM orders o WHERE o.order_id = ledger_entries.order_id),
                '{}'
            )
            WHERE entry_type = 'SETTLEMENT' AND (tax_breakdown_delta_json IS NULL OR tax_breakdown_delta_json = '{}')
            """
        )
        conn.raw_execute(
            """
            UPDATE orders
            SET comm_base_net = item_ex_tax_settled
            WHERE status = 'COMPLETED' AND comm_base_net = '0' AND item_ex_tax_settled != '0'
            """
        )
        conn.raw_execute(
            "INSERT OR IGNORE INTO schema_migrations(version, description) VALUES ('R2_001', 'Round 2 migration & R1 backfill')"
        )

    r3_migrated = conn.raw_execute("SELECT 1 FROM schema_migrations WHERE version = 'R3_001'").fetchone()
    if r3_migrated is None:
        # 为第 1、2 轮已落盘总账分录回填归属国家 country（依次从 orders、org_changes、settlement_rules 反推）
        conn.raw_execute(
            """
            UPDATE ledger_entries
            SET country = COALESCE(
                (SELECT o.country FROM orders o WHERE o.order_id = ledger_entries.order_id),
                (SELECT oc.country FROM org_changes oc WHERE oc.node_id = ledger_entries.merchant_id ORDER BY oc.seq DESC LIMIT 1),
                (SELECT oc2.country FROM org_changes oc2 WHERE oc2.node_id = ledger_entries.agent_id ORDER BY oc2.seq DESC LIMIT 1),
                (SELECT sr.country FROM settlement_rules sr WHERE sr.settlement_currency = ledger_entries.currency ORDER BY sr.seq DESC LIMIT 1),
                'GLOBAL'
            )
            WHERE country IS NULL
            """
        )
        conn.raw_execute(
            "INSERT OR IGNORE INTO schema_migrations(version, description) VALUES ('R3_001', 'Round 3 FX, M&A transfers, withdrawals, bank recon, closed periods & country backfill')"
        )
