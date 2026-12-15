# -*- coding: utf-8 -*-
"""数据库表结构初始化与三轮平滑增量迁移（严禁 DROP TABLE 清空已有线上数据）。"""
from __future__ import annotations

import sqlite3


def ensure_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    """幂等检查并添加缺失列，保障跨轮次在线平滑升级。"""
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    existing = {r["name"] if isinstance(r, sqlite3.Row) else r[1] for r in rows}
    for col, col_def in columns.items():
        if col not in existing:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col}" {col_def}')


def init_or_migrate_schema(conn: sqlite3.Connection) -> None:
    """创建基础表并幂等追加新列与索引。"""
    # 1. 组织架构变更历史表 + 当前快照视图/表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS org_changes (
            change_id TEXT PRIMARY KEY,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_from, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_changes_parent ON org_changes(parent_id)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS org_nodes (
            node_id TEXT PRIMARY KEY,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
    """)

    # 2. 门店状态变更历史表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS store_status_events (
            event_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id, effective_from, recorded_at)")

    # 3. 骑手档案历史与快照表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rider_changes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_changes_rider ON rider_changes(rider_id, effective_from, recorded_at)")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS riders (
            rider_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    # 4. 国家清结算规则表
    conn.execute("""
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
            settlement_delay_days INTEGER NOT NULL DEFAULT 3,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
            ext_config_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from, published_at)")

    # 5. 订单主表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT,
            complete_event_id TEXT,
            cancel_event_id TEXT,
            channel TEXT,
            country TEXT,
            store_id TEXT,
            merchant_id_occ TEXT,
            agent_id_occ TEXT,
            rider_id TEXT,
            order_currency TEXT,
            settlement_currency TEXT,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            fx_rate TEXT,
            rule_id_used TEXT,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL DEFAULT 'NONE',
            ordered_at TEXT,
            created_recorded_at TEXT,
            completed_at TEXT,
            completed_recorded_at TEXT,
            cancelled_at TEXT,
            cancelled_recorded_at TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            lines_json TEXT NOT NULL DEFAULT '[]',
            tax_charged TEXT,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
            customer_paid TEXT,
            pending_complete_json TEXT,
            pending_cancel_json TEXT,
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            net_splits_json TEXT NOT NULL DEFAULT '{}',
            settled_goods_excl_tax TEXT NOT NULL DEFAULT '0',
            settlement_delay_days INTEGER NOT NULL DEFAULT 3,
            release_id TEXT,
            released_at TEXT,
            released_recorded_at TEXT
        )
    """)
    # Round 2 & Round 3 增量列平滑迁移
    ensure_columns(conn, "orders", {
        "initial_splits_json": "TEXT NOT NULL DEFAULT '{}'",
        "initial_tax_breakdown_json": "TEXT NOT NULL DEFAULT '{}'",
        "line_details_json": "TEXT NOT NULL DEFAULT '[]'",
        "pending_refunds_json": "TEXT NOT NULL DEFAULT '[]'",
        "commission_base_excl_tax": "TEXT NOT NULL DEFAULT '0'",
        "platform_commission_initial": "TEXT NOT NULL DEFAULT '0'",
        "agent_commission_initial": "TEXT NOT NULL DEFAULT '0'",
        "platform_coupon_subsidy": "TEXT NOT NULL DEFAULT '0'",
        "agent_coupon_subsidy": "TEXT NOT NULL DEFAULT '0'",
        "merchant_coupon_discount": "TEXT NOT NULL DEFAULT '0'",
        "contract_id_used": "TEXT",
        "pending_holder_merchant_id": "TEXT",
        "pending_holder_agent_id": "TEXT",
    })
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_country_status ON orders(country, status, funds_stage)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id, ordered_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merchant ON orders(merchant_id_occ, completed_at)")

    # 6. 幂等事件记录表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS processed_events (
            event_key TEXT PRIMARY KEY,
            order_id TEXT,
            endpoint TEXT NOT NULL,
            response_json TEXT NOT NULL,
            recorded_at TEXT
        )
    """)

    # 7. 结算批次释放记录表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL DEFAULT 0,
            released_order_ids_json TEXT NOT NULL DEFAULT '[]'
        )
    """)

    # 8. 账户多资金池余额表
    conn.execute("""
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
    """)

    # 9. 账户资金池变动流水表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_movements (
            movement_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            order_id TEXT,
            ref_id TEXT,
            movement_type TEXT NOT NULL,
            pending_delta TEXT NOT NULL DEFAULT '0',
            settled_delta TEXT NOT NULL DEFAULT '0',
            frozen_delta TEXT NOT NULL DEFAULT '0',
            debt_delta TEXT NOT NULL DEFAULT '0',
            withdrawn_delta TEXT NOT NULL DEFAULT '0',
            pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_acc_mov_entity ON account_movements(entity_id, currency, occurred_at, recorded_at)")

    # 10. 五方总账分录表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT UNIQUE NOT NULL,
            order_id TEXT,
            ref_id TEXT,
            entry_type TEXT NOT NULL,
            period TEXT NOT NULL,
            country TEXT,
            currency TEXT NOT NULL,
            store_id TEXT,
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
            explanation TEXT NOT NULL DEFAULT ''
        )
    """)
    ensure_columns(conn, "ledger_entries", {
        "meta_json": "TEXT NOT NULL DEFAULT '{}'",
        "natural_period": "TEXT",
    })
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_period ON ledger_entries(period, country, currency)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_merch ON ledger_entries(merchant_id, period, currency)")

    # -------------------- Round 2 新增业务表 --------------------
    # 11. 联合营销活动表
    conn.execute("""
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
        )
    """)

    # 12. 营销活动预算消耗流水表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_usages (
            usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            coupon_id TEXT,
            subsidy_delta TEXT NOT NULL,
            order_count_delta INTEGER NOT NULL DEFAULT 1,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage ON campaign_usages(campaign_id, occurred_at, recorded_at)")

    # 13. 预绑定优惠券表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_by_order_id TEXT,
            used_at TEXT,
            used_recorded_at TEXT,
            expires_at TEXT,
            recorded_at TEXT NOT NULL
        )
    """)

    # 14. 商家/门店专属协议覆盖表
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_id, target_type, effective_from)")

    # 15. 订单售后退款记录表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_refunds (
            refund_id TEXT PRIMARY KEY,
            event_id TEXT,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL,
            line_refunds_json TEXT NOT NULL DEFAULT '[]',
            refund_items_amount TEXT,
            refund_delivery_amount TEXT NOT NULL DEFAULT '0',
            refund_tax_amount TEXT,
            total_refund_to_customer TEXT NOT NULL,
            fx_rate TEXT,
            refunded_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{}',
            splits_delta_json TEXT NOT NULL DEFAULT '{}',
            tax_breakdown_delta_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, refunded_at, recorded_at)")

    # 16. 骑手配送补贴调整表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS delivery_adjustments (
            adjustment_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            extra_rider_payout TEXT NOT NULL,
            platform_share_ratio TEXT NOT NULL,
            agent_share_ratio TEXT NOT NULL,
            reason TEXT,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    # 17. 投诉争议与冻结仲裁表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            freeze_amount TEXT NOT NULL,
            current_frozen_amount TEXT NOT NULL,
            reason TEXT,
            status TEXT NOT NULL DEFAULT 'OPEN',
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT,
            opened_at TEXT NOT NULL,
            opened_recorded_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_recorded_at TEXT,
            resolve_event_id TEXT
        )
    """)

    # 18. 增值服务费扣收表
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
            period TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vas_merch ON value_added_charges(merchant_id, period, currency)")

    # 19. 穿仓欠款追偿记录表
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

    # 20. 月度阶梯清算回补批次表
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

    # -------------------- Round 3 新增业务表 --------------------
    # 21. 多币种官方牌价与换汇点差表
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fx_rates_pair ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)")

    # 22. 门店所有权并购过户记录表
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from, recorded_at)")

    # 23. 账户提现申请表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            withdrawal_id TEXT PRIMARY KEY,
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
            reconciled_by_txn_id TEXT,
            reconciled_at TEXT,
            reconciled_recorded_at TEXT,
            returned_by_id TEXT,
            returned_at TEXT,
            returned_recorded_at TEXT,
            return_fee TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, payout_currency, status, requested_at)")

    # 24. 银行水单对账记录表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bank_statements (
            bank_txn_id TEXT PRIMARY KEY,
            batch_id TEXT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL DEFAULT '0',
            total_debit TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            requested_withdrawal_ids_json TEXT,
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bank_stmt_entity ON bank_statements(entity_id, currency, status)")

    # 25. 银行退汇冲正表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT,
            returned_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    # 26. 会计期间封账表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            entry_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (country, period)
        )
    """)

    # 27. 年度返点与佣金追溯重算批次表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rebate_recalculations (
            recalc_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            year INTEGER NOT NULL,
            recalculated_at TEXT NOT NULL,
            resolved_period TEXT NOT NULL,
            response_json TEXT NOT NULL
        )
    """)
