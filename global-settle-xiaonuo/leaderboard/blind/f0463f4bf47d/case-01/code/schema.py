# -*- coding: utf-8 -*-
"""数据库 Schema 初始化与非破坏性在线平滑迁移（Round 1 -> Round 2 -> Round 3 终局升级）。"""
from __future__ import annotations

import sqlite3
from db import DatabaseManager, TrackedConnection


def _raw_exec(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> sqlite3.Cursor:
    return super(TrackedConnection, conn).execute(sql, params)


def ensure_column(conn: sqlite3.Connection, table: str, column: str, col_def: str) -> None:
    """幂等检查并在线追加缺失列，严禁删表重建以保护前序轮次落盘数据。"""
    rows = _raw_exec(conn, f'PRAGMA table_info("{table}")').fetchall()
    existing = {r["name"] if isinstance(r, sqlite3.Row) else r[1] for r in rows}
    if column not in existing:
        _raw_exec(conn, f'ALTER TABLE "{table}" ADD COLUMN "{column}" {col_def}')


def init_db_schema(db: DatabaseManager) -> None:
    """幂等创建或增量升级全部数据库表与索引。"""
    conn = db.connect()
    try:
        # 1. 组织树节点变更历史表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS org_changes (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                change_id TEXT UNIQUE NOT NULL,
                node_id TEXT NOT NULL,
                node_type TEXT NOT NULL,
                parent_id TEXT,
                country TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}'
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_from, recorded_at)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_org_changes_parent ON org_changes(parent_id)")

        # 2. 门店营业状态变更事件表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS store_status_events (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                store_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id, effective_from, recorded_at)")

        # 3. 骑手档案与等级变更历史表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS rider_changes (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                rider_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                country TEXT NOT NULL,
                tier TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_rider_changes_rider ON rider_changes(rider_id, effective_from, recorded_at)")

        # 4. 国家清结算规则表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS rules (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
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
                settlement_delay_days INTEGER NOT NULL DEFAULT 0,
                commission_tiers_json TEXT NOT NULL DEFAULT '[]',
                annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
                ext_config_json TEXT NOT NULL DEFAULT '{}'
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from, published_at)")

        # 5. 订单主表（含 Round 2 / Round 3 增量列迁移）
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                create_event_id TEXT,
                channel TEXT,
                country TEXT NOT NULL,
                store_id TEXT NOT NULL,
                rider_id TEXT,
                order_currency TEXT NOT NULL,
                settlement_currency TEXT,
                currency_decimals INTEGER DEFAULT 2,
                fx_rate TEXT,
                fx_rate_used TEXT DEFAULT '1.0000',
                rule_id_used TEXT,
                status TEXT NOT NULL,
                funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
                lines_json TEXT NOT NULL DEFAULT '[]',
                tax_charged TEXT,
                coupons_json TEXT NOT NULL DEFAULT '[]',
                delivery_pricing_json TEXT NOT NULL DEFAULT '{}',
                customer_paid TEXT NOT NULL,
                ordered_at TEXT NOT NULL,
                created_recorded_at TEXT NOT NULL,
                occurred_at TEXT,
                settled_recorded_at TEXT,
                merchant_id_at_occurrence TEXT,
                agent_id_at_occurrence TEXT,
                net_items_amount TEXT DEFAULT '0.00',
                gross_items_amount TEXT DEFAULT '0.00',
                tax_breakdown_json TEXT DEFAULT '{}',
                splits_json TEXT DEFAULT '{}',
                settlement_delay_days INTEGER DEFAULT 0,
                release_id TEXT,
                released_at TEXT,
                release_recorded_at TEXT,
                cancel_stage TEXT,
                fault_party TEXT
            )
        """)
        ensure_column(conn, "orders", "commission_base_amount", "TEXT DEFAULT NULL")
        ensure_column(conn, "orders", "orig_platform_comm", "TEXT DEFAULT NULL")
        ensure_column(conn, "orders", "orig_agent_comm", "TEXT DEFAULT NULL")
        ensure_column(conn, "orders", "platform_subsidy", "TEXT DEFAULT '0.00'")
        ensure_column(conn, "orders", "agent_subsidy", "TEXT DEFAULT '0.00'")
        ensure_column(conn, "orders", "merchant_discount", "TEXT DEFAULT '0.00'")
        ensure_column(conn, "orders", "resolved_coupons_json", "TEXT DEFAULT '[]'")
        ensure_column(conn, "orders", "refunded_customer_total", "TEXT DEFAULT '0.00'")
        ensure_column(conn, "orders", "refunded_items_total", "TEXT DEFAULT '0.00'")
        ensure_column(conn, "orders", "refunded_delivery_total", "TEXT DEFAULT '0.00'")
        ensure_column(conn, "orders", "refunded_line_amounts_json", "TEXT DEFAULT '{}'")

        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_orders_country_stage ON orders(country, funds_stage, occurred_at)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_orders_merchant_occ ON orders(merchant_id_at_occurrence, status, occurred_at)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id, status)")

        # 6. 乱序到达的完单/取消暂存表 & 事件幂等去重表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS pending_order_events (
                order_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                event_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS order_events_seen (
                event_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)

        # 7. 五方总账分录表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS ledger_entries (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT UNIQUE NOT NULL,
                order_id TEXT,
                entry_type TEXT NOT NULL,
                period TEXT NOT NULL,
                country TEXT NOT NULL,
                currency TEXT NOT NULL,
                store_id TEXT,
                merchant_id TEXT,
                agent_id TEXT,
                rider_id TEXT,
                merchant_delta TEXT NOT NULL,
                platform_delta TEXT NOT NULL,
                agent_delta TEXT NOT NULL,
                rider_delta TEXT NOT NULL,
                tax_delta TEXT NOT NULL,
                customer_cash_delta TEXT NOT NULL,
                net_items_delta TEXT NOT NULL DEFAULT '0',
                tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
                funds_effect TEXT NOT NULL DEFAULT 'PENDING',
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                explanation TEXT NOT NULL
            )
        """)
        ensure_column(conn, "ledger_entries", "platform_comm_delta", "TEXT DEFAULT NULL")
        ensure_column(conn, "ledger_entries", "agent_comm_delta", "TEXT DEFAULT NULL")
        ensure_column(conn, "ledger_entries", "ref_id", "TEXT DEFAULT NULL")
        ensure_column(conn, "ledger_entries", "natural_period", "TEXT DEFAULT NULL")

        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq_id)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_ledger_period ON ledger_entries(period, country, currency)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, period)")

        # 8. 待结算在途资金批次表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS account_lots (
                lot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                initial_pending TEXT NOT NULL,
                remaining_pending TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                released_at TEXT,
                release_recorded_at TEXT,
                release_id TEXT
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_lots_order ON account_lots(order_id, status)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_lots_entity ON account_lots(entity_id, currency, status)")

        # 9. 实体多资金池账户快照表与双时间线流水表
        _raw_exec(conn, """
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
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS account_movements (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                movement_type TEXT NOT NULL,
                ref_id TEXT,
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
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_acc_mov_entity ON account_movements(entity_id, currency, recorded_at, occurred_at)")

        # 10. 担保期释放批次幂等记录表
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS settlement_releases (
                release_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                release_until TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                released_orders_count INTEGER NOT NULL DEFAULT 0
            )
        """)

        # ==================== Round 2 业务表 ====================
        _raw_exec(conn, """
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

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS coupons (
                coupon_id TEXT PRIMARY KEY,
                campaign_id TEXT NOT NULL,
                discount_amount TEXT NOT NULL,
                user_id TEXT,
                expires_at TEXT,
                recorded_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ISSUED',
                used_order_id TEXT,
                used_recorded_at TEXT
            )
        """)

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS campaign_usages (
                usage_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id TEXT NOT NULL,
                campaign_id TEXT,
                coupon_id TEXT,
                discount_amount TEXT NOT NULL,
                platform_subsidy TEXT NOT NULL,
                agent_subsidy TEXT NOT NULL,
                merchant_discount TEXT NOT NULL,
                subsidy_consumed TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                occurred_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                reverted_at TEXT,
                reverted_recorded_at TEXT
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_camp_usage_camp ON campaign_usages(campaign_id, status)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_camp_usage_ord ON campaign_usages(order_id, status)")
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_camp_usage_cpn ON campaign_usages(coupon_id, status)")

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS contract_overrides (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                contract_id TEXT UNIQUE NOT NULL,
                target_id TEXT NOT NULL,
                target_type TEXT NOT NULL,
                commission_tiers_json TEXT NOT NULL DEFAULT '[]',
                settlement_delay_days INTEGER,
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from)")

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS refunds (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                refund_id TEXT UNIQUE NOT NULL,
                event_id TEXT,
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
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, seq_id)")

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS pending_refund_events (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                refund_id TEXT UNIQUE NOT NULL,
                event_id TEXT,
                order_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, seq_id)")

        _raw_exec(conn, """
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

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS disputes (
                dispute_id TEXT PRIMARY KEY,
                order_id TEXT,
                merchant_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                freeze_amount TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'OPEN',
                verdict TEXT,
                penalty_total TEXT NOT NULL DEFAULT '0',
                merchant_penalty_ratio TEXT,
                reason TEXT,
                opened_at TEXT NOT NULL,
                opened_recorded_at TEXT NOT NULL,
                resolved_event_id TEXT,
                resolved_at TEXT,
                resolved_recorded_at TEXT
            )
        """)

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS vas_charges (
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
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON vas_charges(merchant_id, period, currency)")

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS debt_clawbacks (
                clawback_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                recovered_amount TEXT NOT NULL,
                remaining_debt TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)

        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS bracket_settlements (
                settlement_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                period TEXT NOT NULL,
                settled_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                response_json TEXT NOT NULL
            )
        """)

        # ==================== Round 3 新增业务表 ====================
        # 21. 多币种官方牌价与换汇点差表 (#29, #30)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS fx_rates (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                base_currency TEXT NOT NULL,
                quote_currency TEXT NOT NULL,
                rate TEXT NOT NULL,
                spread_bps INTEGER NOT NULL DEFAULT 0,
                effective_date TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_fx_rates_pair ON fx_rates(base_currency, quote_currency, effective_date)")

        # 22. 门店所有权并购过户记录表 (#31)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS store_transfers (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                transfer_id TEXT UNIQUE NOT NULL,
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
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from)")

        # 23. 实体提现申请单表 (#32, #33, #34)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS withdrawals (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                withdrawal_id TEXT UNIQUE NOT NULL,
                entity_id TEXT NOT NULL,
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                payout_currency TEXT NOT NULL,
                payout_amount TEXT NOT NULL,
                fx_rate_applied TEXT NOT NULL DEFAULT '1.0000',
                status TEXT NOT NULL DEFAULT 'PENDING',
                bank_txn_id TEXT,
                requested_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                reconciled_at TEXT,
                reconciled_recorded_at TEXT,
                returned_at TEXT,
                returned_recorded_at TEXT
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, payout_currency, status)")

        # 24. 银行回单水单核销对账表 (#33)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS bank_statements (
                seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                bank_txn_id TEXT UNIQUE NOT NULL,
                batch_id TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                paid_amount TEXT NOT NULL,
                bank_fee TEXT NOT NULL DEFAULT '0.00',
                paid_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                requested_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
                has_explicit_withdrawal_ids INTEGER NOT NULL DEFAULT 0,
                matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'UNMATCHED',
                matched_recorded_at TEXT
            )
        """)
        _raw_exec(conn, "CREATE INDEX IF NOT EXISTS idx_bank_stmt_entity ON bank_statements(entity_id, currency, status)")

        # 25. 银行退汇冲正记录表 (#34)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS bank_returns (
                return_id TEXT PRIMARY KEY,
                withdrawal_id TEXT NOT NULL,
                return_fee TEXT NOT NULL,
                reason TEXT,
                returned_at TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
        """)

        # 26. 会计期间封账记录表 (#35, #36)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS closed_periods (
                country TEXT NOT NULL,
                period TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                entry_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (country, period)
            )
        """)

        # 27. 年度返点与累进佣金跨期追溯重算记录表 (#37)
        _raw_exec(conn, """
            CREATE TABLE IF NOT EXISTS rebate_recalculations (
                recalc_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                year INTEGER NOT NULL,
                recalculated_at TEXT NOT NULL,
                resolved_period TEXT NOT NULL,
                response_json TEXT NOT NULL
            )
        """)

        conn.commit()
    finally:
        conn.close()
