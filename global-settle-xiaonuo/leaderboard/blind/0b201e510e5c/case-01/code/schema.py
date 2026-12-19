# -*- coding: utf-8 -*-
"""数据库表结构初始化与三轮在线非破坏性平滑增量迁移管理。"""
from __future__ import annotations

import sqlite3


def _ensure_columns(conn: sqlite3.Connection, table: str, columns: list[tuple[str, str]]) -> None:
    existing = {row["name"] for row in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    for col_name, col_def in columns:
        if col_name not in existing:
            conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{col_name}" {col_def}')


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等创建表与索引，并通过 PRAGMA table_info 在线补齐新增列（绝不 DROP TABLE）。"""
    # 1. 幂等事件去重表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS idempotency_events (
            event_scope TEXT NOT NULL,
            event_id TEXT NOT NULL,
            order_id TEXT,
            response_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            PRIMARY KEY (event_scope, event_id)
        )
    """)

    # 2. 组织节点与变更历史
    conn.execute("""
        CREATE TABLE IF NOT EXISTS org_nodes (
            node_id TEXT PRIMARY KEY,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS org_changes (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            metadata_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_from, seq)")

    # 3. 门店营业状态与变更历史
    conn.execute("""
        CREATE TABLE IF NOT EXISTS store_status_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id, effective_from, seq)")

    # 4. 骑手档案与历史
    conn.execute("""
        CREATE TABLE IF NOT EXISTS riders (
            rider_id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT '',
            tier TEXT NOT NULL DEFAULT 'STANDARD',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rider_changes (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT '',
            tier TEXT NOT NULL DEFAULT 'STANDARD',
            effective_from TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rider_changes_rider ON rider_changes(rider_id, effective_from, seq)")

    # 5. 国家清结算规则表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rules (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT NOT NULL UNIQUE,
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
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from, published_at)")

    # 6. 订单主表（含 Round 2 增量字段在线迁移）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT,
            channel TEXT NOT NULL DEFAULT 'APP',
            country TEXT NOT NULL DEFAULT '',
            store_id TEXT NOT NULL DEFAULT '',
            merchant_id_at_occurrence TEXT NOT NULL DEFAULT '',
            agent_id_at_occurrence TEXT NOT NULL DEFAULT '',
            rider_id TEXT,
            order_currency TEXT NOT NULL DEFAULT '',
            settlement_currency TEXT NOT NULL DEFAULT '',
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            rule_id_used TEXT,
            lines_json TEXT NOT NULL DEFAULT '[]',
            tax_charged TEXT,
            coupons_json TEXT NOT NULL DEFAULT '[]',
            delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
            customer_paid TEXT NOT NULL DEFAULT '0',
            ordered_at TEXT,
            created_recorded_at TEXT,
            status TEXT NOT NULL DEFAULT 'PENDING_CREATE',
            funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
            settled_at TEXT,
            settled_recorded_at TEXT,
            release_due_at TEXT,
            released_at TEXT,
            released_recorded_at TEXT,
            release_id TEXT,
            net_goods_gmv TEXT NOT NULL DEFAULT '0',
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            splits_json TEXT NOT NULL DEFAULT '{}',
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            extra_json TEXT NOT NULL DEFAULT '{}'
        )
    """)
    _ensure_columns(conn, "orders", [
        ("contract_id_used", "TEXT"),
        ("coupon_alloc_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("refund_state_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("beneficiary_merchant_id", "TEXT"),
        ("beneficiary_agent_id", "TEXT"),
    ])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_country_stage ON orders(country, funds_stage, release_due_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_merchant_settled ON orders(merchant_id_at_occurrence, status, settled_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")

    # 7. 乱序暂存订单完成/取消事件表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pending_order_events (
            order_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            event_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    # 8. 结算释放批次表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS settlement_releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    # 9. 总账分录表（五方守恒核心台账 + Round 2 分类税明细列）
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ledger_entries (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id TEXT NOT NULL UNIQUE,
            order_id TEXT,
            ref_id TEXT,
            entry_type TEXT NOT NULL,
            period TEXT NOT NULL,
            country TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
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
            funds_pool TEXT NOT NULL DEFAULT 'PENDING',
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            explanation TEXT NOT NULL DEFAULT ''
        )
    """)
    _ensure_columns(conn, "ledger_entries", [
        ("tax_breakdown_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("meta_json", "TEXT NOT NULL DEFAULT '{}'"),
    ])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_period ON ledger_entries(period, country, recorded_at)")

    # 10. 实体多资金池账户快照表 + 账户资金流水表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_balances (
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            pending_balance TEXT NOT NULL DEFAULT '0',
            settled_balance TEXT NOT NULL DEFAULT '0',
            frozen_balance TEXT NOT NULL DEFAULT '0',
            debt_balance TEXT NOT NULL DEFAULT '0',
            withdrawn_total TEXT NOT NULL DEFAULT '0',
            pending_withdrawal TEXT NOT NULL DEFAULT '0',
            PRIMARY KEY (entity_id, currency)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS account_movements (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            pending_delta TEXT NOT NULL DEFAULT '0',
            settled_delta TEXT NOT NULL DEFAULT '0',
            frozen_delta TEXT NOT NULL DEFAULT '0',
            debt_delta TEXT NOT NULL DEFAULT '0',
            withdrawn_delta TEXT NOT NULL DEFAULT '0',
            pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
            ref_type TEXT NOT NULL,
            ref_id TEXT,
            order_id TEXT,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_acc_mov_entity ON account_movements(entity_id, currency, recorded_at, seq)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_acc_mov_order ON account_movements(order_id)")

    # ==================== Round 2 新增业务表 ====================

    # 11. 联合营销活动池与预算消耗流水表
    conn.execute("""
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
            effective_to TEXT,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS campaign_usages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            coupon_id TEXT,
            subsidy_delta TEXT NOT NULL,
            orders_delta INTEGER NOT NULL DEFAULT 1,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage ON campaign_usages(campaign_id, recorded_at, seq)")

    # 12. 预绑定单次核销优惠券表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            expires_at TEXT,
            recorded_at TEXT NOT NULL,
            used_recorded_at TEXT
        )
    """)

    # 13. 商家/门店专属协议覆盖表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS contract_overrides (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            contract_id TEXT NOT NULL UNIQUE,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL DEFAULT '[]',
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_to TEXT,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from)")

    # 14. 售后退款记录表与乱序暂存退款表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS order_refunds (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'APPLIED',
            total_refund_to_customer TEXT NOT NULL,
            settlement_refund_amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            payload_json TEXT NOT NULL,
            splits_delta_json TEXT NOT NULL DEFAULT '{}',
            gmv_delta TEXT NOT NULL DEFAULT '0',
            refunded_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, seq)")

    # 15. 骑手额外配送补贴调整表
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

    # 16. 投诉争议冻结与仲裁表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS disputes (
            dispute_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            merchant_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            initial_freeze_amount TEXT NOT NULL,
            frozen_amount TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'OPEN',
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT,
            reason TEXT NOT NULL DEFAULT '',
            opened_at TEXT NOT NULL,
            opened_recorded_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_recorded_at TEXT,
            resolve_event_id TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, status)")

    # 17. 增值服务费扣收表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS vas_charges (
            charge_id TEXT PRIMARY KEY,
            merchant_id TEXT NOT NULL,
            country TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            service_type TEXT NOT NULL,
            amount_ex_tax TEXT NOT NULL,
            tax_rate TEXT NOT NULL,
            tax_amount TEXT NOT NULL,
            total_charged TEXT NOT NULL,
            debt_incurred TEXT NOT NULL,
            period TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON vas_charges(merchant_id, period, currency)")

    # 18. 欠款主动追偿与月度阶梯清算批次表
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
            response_json TEXT NOT NULL,
            settled_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)

    # ==================== Round 3 终局新增业务表 ====================

    # 19. 多币种官方牌价与换汇点差表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS fx_rates (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            base_currency TEXT NOT NULL,
            quote_currency TEXT NOT NULL,
            rate TEXT NOT NULL,
            spread_bps INTEGER NOT NULL DEFAULT 0,
            effective_date TEXT NOT NULL,
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fx_pair_date ON fx_rates(base_currency, quote_currency, effective_date, seq)")

    # 20. 门店并购过户记录表
    conn.execute("""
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
            recorded_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from, seq)")

    # 21. 提现申请单表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS withdrawals (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            withdrawal_id TEXT NOT NULL UNIQUE,
            entity_id TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            payout_currency TEXT NOT NULL,
            payout_decimals INTEGER NOT NULL DEFAULT 2,
            payout_amount TEXT NOT NULL,
            fx_rate_after_spread TEXT NOT NULL DEFAULT '1.0000',
            status TEXT NOT NULL DEFAULT 'PENDING',
            matched_bank_txn_id TEXT,
            requested_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            reconciled_recorded_at TEXT,
            returned_recorded_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wd_entity_status ON withdrawals(entity_id, payout_currency, status, requested_at, seq)")

    # 22. 银行水单对账表与退汇冲正表
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bank_statements (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            bank_txn_id TEXT NOT NULL UNIQUE,
            batch_id TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL DEFAULT 2,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL DEFAULT '0',
            total_debit TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            requested_withdrawal_ids_json TEXT,
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'UNMATCHED',
            recorded_at TEXT NOT NULL,
            matched_recorded_at TEXT
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_bs_entity_status ON bank_statements(entity_id, currency, status, seq)")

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

    # 23. 会计期间封账表与年度返点追溯重算表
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
            response_json TEXT NOT NULL,
            recalculated_at TEXT NOT NULL
        )
    """)
