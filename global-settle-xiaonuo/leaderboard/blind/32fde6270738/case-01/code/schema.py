# -*- coding: utf-8 -*-
"""数据库 Schema 初始化与跨轮次在线非破坏性平滑迁移管理。

严守红线：绝不执行 DROP TABLE 删除已有业务表！
Round 1 → Round 2 → Round 3 新增列均通过 ensure_column 检查 PRAGMA table_info 后执行 ALTER TABLE ADD COLUMN。
"""
from __future__ import annotations

from db import DatabaseManager, TrackedConnection


def ensure_column(raw_exec, table: str, column: str, col_def: str) -> None:
    rows = raw_exec(f'PRAGMA table_info("{table}")').fetchall()
    existing = {r[1] for r in rows}
    if column not in existing:
        raw_exec(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {col_def}')


def init_schema(db: DatabaseManager) -> None:
    with db._init_lock, db._write_lock:
        conn = db.connect()
        raw_exec = super(TrackedConnection, conn).execute
        try:
            raw_exec("BEGIN IMMEDIATE")

            # 0. Schema 元信息表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS schema_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value TEXT NOT NULL
                )
                """
            )

            # 1. 组织架构变更历史表与最新物化快照表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS org_changes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    change_id TEXT NOT NULL UNIQUE,
                    node_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    parent_id TEXT,
                    country TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id, effective_ms DESC, recorded_ms DESC, seq DESC)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_org_changes_parent ON org_changes(parent_id)")

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS org_nodes (
                    node_id TEXT PRIMARY KEY,
                    node_type TEXT NOT NULL,
                    parent_id TEXT,
                    country TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_org_nodes_parent ON org_nodes(parent_id)")

            # 2. 门店营业状态变更历史表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS store_status_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    store_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    effective_from TEXT NOT NULL,
                    effective_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_store_status_lookup ON store_status_events(store_id, effective_ms DESC, recorded_ms DESC, seq DESC)")

            # 3. 骑手档案变更历史与当前快照表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS rider_changes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    rider_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    country TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_rider_changes_lookup ON rider_changes(rider_id, effective_ms DESC, recorded_ms DESC, seq DESC)")

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS riders (
                    rider_id TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    country TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )

            # 4. 国家清结算规则表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS settlement_rules (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    rule_id TEXT NOT NULL UNIQUE,
                    country TEXT NOT NULL,
                    settlement_currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_from_ms INTEGER NOT NULL,
                    effective_to TEXT,
                    effective_to_ms INTEGER,
                    published_at TEXT NOT NULL,
                    published_ms INTEGER NOT NULL,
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
            raw_exec("CREATE INDEX IF NOT EXISTS idx_rules_country_time ON settlement_rules(country, published_ms DESC, effective_from_ms DESC)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_rules_currency ON settlement_rules(settlement_currency, published_ms DESC)")

            # 5. 订单主表（兼容 Round 1 老表并在线平滑扩展 Round 2 列）
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    create_event_id TEXT NOT NULL UNIQUE,
                    channel TEXT NOT NULL,
                    country TEXT NOT NULL,
                    store_id TEXT NOT NULL,
                    rider_id TEXT,
                    order_currency TEXT NOT NULL,
                    settlement_currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    fx_rate_used TEXT NOT NULL,
                    rule_id_used TEXT NOT NULL,
                    lines_json TEXT NOT NULL,
                    tax_charged TEXT,
                    coupons_json TEXT NOT NULL DEFAULT '[]',
                    delivery_pricing_json TEXT NOT NULL,
                    customer_paid TEXT NOT NULL,
                    customer_paid_settle TEXT NOT NULL,
                    item_net_settle TEXT NOT NULL DEFAULT '0',
                    ordered_at TEXT NOT NULL,
                    ordered_ms INTEGER NOT NULL,
                    create_recorded_at TEXT NOT NULL,
                    create_recorded_ms INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    funds_stage TEXT NOT NULL DEFAULT 'UNSETTLED',
                    merchant_id_occ TEXT NOT NULL,
                    agent_id_occ TEXT NOT NULL,
                    settled_event_id TEXT,
                    settled_at TEXT,
                    settled_ms INTEGER,
                    settled_period TEXT,
                    settled_recorded_at TEXT,
                    settled_recorded_ms INTEGER,
                    cancel_stage TEXT,
                    cancel_fault_party TEXT,
                    tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
                    net_splits_json TEXT NOT NULL DEFAULT '{}',
                    escrow_merchant TEXT NOT NULL DEFAULT '0',
                    escrow_agent TEXT NOT NULL DEFAULT '0',
                    escrow_rider TEXT NOT NULL DEFAULT '0',
                    maturity_at TEXT,
                    maturity_ms INTEGER,
                    release_id TEXT,
                    released_at TEXT,
                    release_recorded_at TEXT,
                    release_recorded_ms INTEGER
                )
                """
            )
            # Round 2 & Round 3 在线平滑增量迁表列（保留前序轮次全部既有数据）
            ensure_column(raw_exec, "orders", "settled_period", "TEXT")
            ensure_column(raw_exec, "orders", "posting_period", "TEXT")
            ensure_column(raw_exec, "orders", "escrow_holder_merchant_id", "TEXT")
            ensure_column(raw_exec, "orders", "coupon_details_json", "TEXT NOT NULL DEFAULT '[]'")
            ensure_column(raw_exec, "orders", "contract_id_used", "TEXT")
            ensure_column(raw_exec, "orders", "effective_comm_base_settle", "TEXT")
            ensure_column(raw_exec, "orders", "refunded_comm_base_settle", "TEXT NOT NULL DEFAULT '0'")
            ensure_column(raw_exec, "orders", "initial_p_comm_settle", "TEXT")
            ensure_column(raw_exec, "orders", "initial_a_comm_settle", "TEXT")
            ensure_column(raw_exec, "orders", "refunded_p_comm_settle", "TEXT NOT NULL DEFAULT '0'")
            ensure_column(raw_exec, "orders", "refunded_a_comm_settle", "TEXT NOT NULL DEFAULT '0'")
            ensure_column(raw_exec, "orders", "settlement_snapshot_json", "TEXT NOT NULL DEFAULT '{}'")

            raw_exec("CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, maturity_ms)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id_occ, status, settled_period)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_orders_rider ON orders(rider_id, settlement_currency, status)")

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS pending_order_events (
                    order_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    event_id TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )

            # 6. 担保释放批次幂等记录表
            raw_exec(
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

            # 7. 五方全科目总账分录表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS ledger_entries (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    order_id TEXT,
                    entry_type TEXT NOT NULL,
                    period TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    country TEXT NOT NULL DEFAULT '',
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
                    occurred_at TEXT NOT NULL,
                    occurred_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    explanation TEXT NOT NULL DEFAULT '',
                    ref_id TEXT
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq ASC)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_ledger_period ON ledger_entries(country, period, recorded_ms)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, period)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency, period)")

            # 8. 实体多资金池物化账户表 + 双时间线资金池变动流水表
            raw_exec(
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
                    updated_at TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (entity_id, currency)
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS account_movements (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    entity_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    pending_delta TEXT NOT NULL DEFAULT '0',
                    settled_delta TEXT NOT NULL DEFAULT '0',
                    frozen_delta TEXT NOT NULL DEFAULT '0',
                    debt_delta TEXT NOT NULL DEFAULT '0',
                    withdrawn_delta TEXT NOT NULL DEFAULT '0',
                    pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
                    occurred_at TEXT NOT NULL,
                    occurred_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    ref_id TEXT
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_acc_mov_asof ON account_movements(entity_id, currency, recorded_ms, seq)")

            # ==================== Round 2 新增业务表 ====================

            # 9. 联合营销活动池与预算消耗流水表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS campaigns (
                    campaign_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    budget_cap TEXT NOT NULL,
                    budget_used TEXT NOT NULL DEFAULT '0',
                    orders_count INTEGER NOT NULL DEFAULT 0,
                    platform_ratio TEXT NOT NULL,
                    agent_ratio TEXT NOT NULL,
                    merchant_ratio TEXT NOT NULL,
                    min_order_amount TEXT NOT NULL DEFAULT '0',
                    allowed_categories_json TEXT NOT NULL DEFAULT '[]',
                    effective_from TEXT NOT NULL,
                    effective_from_ms INTEGER NOT NULL,
                    effective_to TEXT,
                    effective_to_ms INTEGER,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS campaign_usages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    campaign_id TEXT NOT NULL,
                    order_id TEXT NOT NULL,
                    budget_delta TEXT NOT NULL,
                    orders_delta INTEGER NOT NULL,
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_camp_usage_asof ON campaign_usages(campaign_id, recorded_ms, seq)")

            # 10. 单次核销优惠券绑定表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS bound_coupons (
                    coupon_id TEXT PRIMARY KEY,
                    campaign_id TEXT NOT NULL,
                    discount_amount TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ISSUED',
                    used_order_id TEXT,
                    expires_at TEXT,
                    expires_ms INTEGER,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS used_inline_coupons (
                    coupon_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL
                )
                """
            )

            # 11. 商家/门店专属协议覆盖表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS contract_overrides (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    contract_id TEXT NOT NULL UNIQUE,
                    target_id TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    commission_tiers_json TEXT NOT NULL,
                    settlement_delay_days INTEGER,
                    effective_from TEXT NOT NULL,
                    effective_from_ms INTEGER NOT NULL,
                    effective_to TEXT,
                    effective_to_ms INTEGER,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, recorded_ms DESC, effective_from_ms DESC)")

            # 12. 售后部分/全额退款记录与乱序暂存表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS order_refunds (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    refund_id TEXT NOT NULL UNIQUE,
                    event_id TEXT NOT NULL UNIQUE,
                    order_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    period TEXT NOT NULL,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    total_refund_order_ccy TEXT NOT NULL,
                    total_refund_settle TEXT NOT NULL,
                    refund_delivery_settle TEXT NOT NULL,
                    line_refunds_settle_json TEXT NOT NULL DEFAULT '{}',
                    tax_breakdown_delta_json TEXT NOT NULL DEFAULT '{}',
                    splits_delta_json TEXT NOT NULL DEFAULT '{}',
                    refunded_at TEXT NOT NULL,
                    refunded_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, seq ASC)")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_refunds_merchant_period ON order_refunds(merchant_id, period, currency, recorded_ms)")

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS pending_refund_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    refund_id TEXT NOT NULL UNIQUE,
                    event_id TEXT NOT NULL UNIQUE,
                    order_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, seq ASC)")

            # 13. 已完单追加骑手补贴表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS delivery_adjustments (
                    adjustment_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    extra_rider_payout TEXT NOT NULL,
                    platform_share_ratio TEXT NOT NULL,
                    agent_share_ratio TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )

            # 14. 投诉争议冻结与仲裁表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS disputes (
                    dispute_id TEXT PRIMARY KEY,
                    order_id TEXT,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    initial_freeze_amount TEXT NOT NULL,
                    frozen_amount TEXT NOT NULL,
                    status TEXT NOT NULL,
                    verdict TEXT,
                    penalty_total TEXT NOT NULL DEFAULT '0',
                    merchant_penalty_ratio TEXT,
                    reason TEXT NOT NULL DEFAULT '',
                    opened_at TEXT NOT NULL,
                    opened_ms INTEGER NOT NULL,
                    open_recorded_at TEXT NOT NULL,
                    open_recorded_ms INTEGER NOT NULL,
                    resolve_event_id TEXT,
                    resolved_at TEXT,
                    resolved_recorded_at TEXT,
                    resolved_recorded_ms INTEGER
                )
                """
            )
            ensure_column(raw_exec, "disputes", "frozen_merchant_id", "TEXT")
            raw_exec("CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id)")

            # 15. 增值服务费扣收表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS vas_charges (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    charge_id TEXT NOT NULL UNIQUE,
                    merchant_id TEXT NOT NULL,
                    country TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    service_type TEXT NOT NULL,
                    amount_ex_tax TEXT NOT NULL,
                    tax_rate TEXT NOT NULL,
                    tax_amount TEXT NOT NULL,
                    total_charged TEXT NOT NULL,
                    debt_incurred TEXT NOT NULL,
                    period TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON vas_charges(merchant_id, period, currency, recorded_ms)")

            # 16. 穿仓欠款主动追偿记录表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS debt_clawbacks (
                    clawback_id TEXT PRIMARY KEY,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recovered_amount TEXT NOT NULL,
                    remaining_debt TEXT NOT NULL
                )
                """
            )

            # 17. 月度超额累进阶梯清算批次与累计已调差额表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS bracket_settlements (
                    settlement_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    settled_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS merchant_period_bracket_adj (
                    merchant_id TEXT NOT NULL,
                    period TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    cum_p_comm_adj TEXT NOT NULL DEFAULT '0',
                    cum_a_comm_adj TEXT NOT NULL DEFAULT '0',
                    PRIMARY KEY (merchant_id, period, currency)
                )
                """
            )

            # ==================== Round 3 新增业务表 ====================

            # 18. 多币种官方牌价与换汇点差表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS fx_rates (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    base_currency TEXT NOT NULL,
                    quote_currency TEXT NOT NULL,
                    rate TEXT NOT NULL,
                    spread_bps INTEGER NOT NULL DEFAULT 0,
                    effective_date TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_fx_rates_lookup ON fx_rates(base_currency, quote_currency, effective_date DESC, recorded_ms DESC, seq DESC)")

            # 19. 门店所有权并购过户记录表
            raw_exec(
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
                    effective_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_ms ASC, seq ASC)")

            # 20. 提现申请、银行回单对账批次与退汇冲正表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS withdrawals (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    withdrawal_id TEXT NOT NULL UNIQUE,
                    entity_id TEXT NOT NULL,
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
                    requested_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    reconciled_bank_txn_id TEXT,
                    reconciled_at TEXT,
                    reconciled_recorded_at TEXT,
                    reconciled_recorded_ms INTEGER,
                    return_id TEXT,
                    returned_at TEXT,
                    return_recorded_at TEXT,
                    return_recorded_ms INTEGER
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_withdrawals_pending ON withdrawals(entity_id, payout_currency, status, requested_ms ASC, seq ASC)")

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS bank_statement_batches (
                    batch_id TEXT PRIMARY KEY,
                    recorded_at TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS bank_statements (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    bank_txn_id TEXT NOT NULL UNIQUE,
                    batch_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    paid_amount TEXT NOT NULL,
                    bank_fee TEXT NOT NULL,
                    total_debit TEXT NOT NULL,
                    paid_at TEXT NOT NULL,
                    paid_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    requested_withdrawal_ids_json TEXT,
                    status TEXT NOT NULL,
                    matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
                    matched_recorded_ms INTEGER
                )
                """
            )
            raw_exec("CREATE INDEX IF NOT EXISTS idx_bank_stmt_unmatched ON bank_statements(entity_id, currency, status, seq ASC)")

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS bank_returns (
                    return_id TEXT PRIMARY KEY,
                    withdrawal_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    currency_decimals INTEGER NOT NULL,
                    principal_amount TEXT NOT NULL,
                    return_fee TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    returned_at TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL
                )
                """
            )

            # 21. 会计期间封账表与年度返点追溯重算记录表
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS closed_periods (
                    country TEXT NOT NULL,
                    period TEXT NOT NULL,
                    closed_at TEXT NOT NULL,
                    closed_ms INTEGER NOT NULL,
                    recorded_at TEXT NOT NULL,
                    recorded_ms INTEGER NOT NULL,
                    entry_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (country, period)
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS annual_recalculations (
                    recalc_id TEXT PRIMARY KEY,
                    country TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    recalculated_at TEXT NOT NULL,
                    resolved_period TEXT NOT NULL,
                    response_json TEXT NOT NULL
                )
                """
            )

            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS merchant_annual_recalc_adj (
                    country TEXT NOT NULL,
                    year INTEGER NOT NULL,
                    merchant_id TEXT NOT NULL,
                    currency TEXT NOT NULL,
                    cum_p_adj TEXT NOT NULL DEFAULT '0',
                    cum_a_adj TEXT NOT NULL DEFAULT '0',
                    PRIMARY KEY (country, year, merchant_id, currency)
                )
                """
            )

            # 22. 乱序暂存生命周期追踪日志（支持 audit/snapshot 精确 as_of 时光还原）
            raw_exec(
                """
                CREATE TABLE IF NOT EXISTS ooo_lifecycle_log (
                    item_key TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    ref_id TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    staged_recorded_at TEXT NOT NULL,
                    staged_recorded_ms INTEGER NOT NULL,
                    resolved_recorded_at TEXT,
                    resolved_recorded_ms INTEGER
                )
                """
            )

            # 回填前序轮次老订单与争议记录新增辅助列（非破坏性在线增量回填）
            raw_exec(
                """
                UPDATE orders
                SET settled_period = substr(settled_at, 1, 7)
                WHERE settled_period IS NULL AND settled_at IS NOT NULL
                """
            )
            raw_exec(
                """
                UPDATE orders
                SET posting_period = settled_period
                WHERE posting_period IS NULL AND settled_period IS NOT NULL
                """
            )
            raw_exec(
                """
                UPDATE orders
                SET escrow_holder_merchant_id = merchant_id_occ
                WHERE escrow_holder_merchant_id IS NULL
                """
            )
            raw_exec(
                """
                UPDATE disputes
                SET frozen_merchant_id = merchant_id
                WHERE frozen_merchant_id IS NULL
                """
            )
            raw_exec(
                """
                INSERT OR IGNORE INTO ooo_lifecycle_log (
                    item_key, kind, ref_id, target_id, staged_recorded_at, staged_recorded_ms
                )
                SELECT
                    'ORD_EVT:' || order_id,
                    'ORDER_' || event_type,
                    event_id,
                    order_id,
                    recorded_at,
                    recorded_ms
                FROM pending_order_events
                """
            )
            raw_exec(
                """
                INSERT OR IGNORE INTO ooo_lifecycle_log (
                    item_key, kind, ref_id, target_id, staged_recorded_at, staged_recorded_ms
                )
                SELECT
                    'REF_EVT:' || refund_id,
                    'ORDER_REFUND',
                    refund_id,
                    order_id,
                    recorded_at,
                    recorded_ms
                FROM pending_refund_events
                """
            )

            raw_exec(
                "INSERT OR REPLACE INTO schema_meta(meta_key, meta_value) VALUES ('schema_round', '3')"
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
