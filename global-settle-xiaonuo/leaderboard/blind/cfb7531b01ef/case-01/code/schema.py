# -*- coding: utf-8 -*-
"""非破坏性在线 SQLite Schema 初始化与增量迁移引擎（Round 1 -> Round 2 -> Round 3 平滑演进）。

所有建表与索引均保持幂等（CREATE IF NOT EXISTS），对既有表的列扩展均通过
PRAGMA table_info 检测后执行 ALTER TABLE ADD COLUMN 并做无损数据回填，严禁删表或清空既有业务数据。
"""
from __future__ import annotations

from decimal import Decimal
import sqlite3

SCHEMA_VERSION = "3"

_DDL_ROUND1 = [
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS org_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        change_id TEXT UNIQUE NOT NULL,
        node_id TEXT NOT NULL,
        node_type TEXT NOT NULL,
        parent_id TEXT,
        country TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_org_versions_node ON org_versions(node_id, effective_from, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_org_versions_rec ON org_versions(recorded_at, node_id)",
    """
    CREATE TABLE IF NOT EXISTS store_status_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT UNIQUE NOT NULL,
        store_id TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_store_status_lookup ON store_status_events(store_id, effective_from, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS rider_versions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        rider_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        country TEXT NOT NULL,
        tier TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        UNIQUE(rider_id, effective_from, recorded_at)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rider_versions_lookup ON rider_versions(rider_id, effective_from, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_rider_versions_agent ON rider_versions(agent_id, rider_id)",
    """
    CREATE TABLE IF NOT EXISTS rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_rules_lookup ON rules(country, effective_from, published_at)",
    "CREATE INDEX IF NOT EXISTS idx_rules_currency ON rules(settlement_currency)",
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        create_event_id TEXT UNIQUE NOT NULL,
        channel TEXT NOT NULL DEFAULT 'APP',
        country TEXT NOT NULL,
        store_id TEXT NOT NULL,
        rider_id TEXT,
        order_currency TEXT NOT NULL,
        settlement_currency TEXT,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        fx_rate_input TEXT,
        fx_rate_used TEXT,
        rule_id_used TEXT,
        lines_json TEXT NOT NULL,
        tax_charged TEXT,
        coupons_json TEXT NOT NULL DEFAULT '[]',
        delivery_pricing_json TEXT NOT NULL,
        customer_paid TEXT NOT NULL,
        ordered_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'CREATED',
        funds_stage TEXT NOT NULL DEFAULT 'NONE',
        completed_at TEXT,
        completed_recorded_at TEXT,
        cancelled_at TEXT,
        cancelled_recorded_at TEXT,
        cancel_stage TEXT,
        cancel_fault_party TEXT,
        merchant_id_at_occurrence TEXT,
        agent_id_at_occurrence TEXT,
        goods_net_settled TEXT NOT NULL DEFAULT '0',
        tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
        pending_merchant TEXT NOT NULL DEFAULT '0',
        pending_agent TEXT NOT NULL DEFAULT '0',
        pending_rider TEXT NOT NULL DEFAULT '0',
        release_due_at TEXT,
        release_id TEXT,
        released_at TEXT,
        settlement_period TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, release_due_at)",
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id_at_occurrence, settlement_period, status)",
    "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)",
    """
    CREATE TABLE IF NOT EXISTS pending_order_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT UNIQUE NOT NULL,
        order_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pending_events_order ON pending_order_events(order_id, id)",
    """
    CREATE TABLE IF NOT EXISTS processed_events (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        ref_id TEXT NOT NULL,
        response_json TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT UNIQUE NOT NULL,
        order_id TEXT,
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, recorded_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_period ON ledger_entries(period, currency)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, period, currency)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency, period)",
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
    """,
    """
    CREATE TABLE IF NOT EXISTS account_movements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        pool TEXT NOT NULL,
        delta TEXT NOT NULL,
        order_id TEXT,
        ref_id TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_movements_entity_asof ON account_movements(entity_id, currency, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS settlement_releases (
        release_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        release_until TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        released_orders_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS merchant_monthly_gmv (
        merchant_id TEXT NOT NULL,
        period TEXT NOT NULL,
        currency TEXT NOT NULL,
        completed_gmv TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY (merchant_id, period, currency)
    )
    """,
]

_DDL_ROUND2 = [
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
        agent_ratio TEXT NOT NULL DEFAULT '0',
        merchant_ratio TEXT NOT NULL,
        min_order_amount TEXT NOT NULL DEFAULT '0',
        allowed_categories_json TEXT NOT NULL DEFAULT '[]',
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS campaign_budget_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id TEXT NOT NULL,
        order_id TEXT NOT NULL,
        budget_delta TEXT NOT NULL,
        order_count_delta INTEGER NOT NULL DEFAULT 0,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_camp_events_lookup ON campaign_budget_events(campaign_id, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_camp_events_order ON campaign_budget_events(order_id)",
    """
    CREATE TABLE IF NOT EXISTS coupons (
        coupon_id TEXT PRIMARY KEY,
        campaign_id TEXT NOT NULL,
        discount_amount TEXT NOT NULL,
        user_id TEXT NOT NULL DEFAULT '',
        expires_at TEXT,
        status TEXT NOT NULL DEFAULT 'ISSUED',
        used_order_id TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_coupons_order ON coupons(used_order_id)",
    """
    CREATE TABLE IF NOT EXISTS contract_overrides (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        contract_id TEXT UNIQUE NOT NULL,
        target_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        commission_tiers_json TEXT NOT NULL DEFAULT '[]',
        settlement_delay_days INTEGER,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS order_refunds (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        refund_id TEXT UNIQUE NOT NULL,
        event_id TEXT UNIQUE NOT NULL,
        order_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        currency TEXT NOT NULL,
        total_refund_to_customer TEXT NOT NULL,
        refund_delivery_amount TEXT NOT NULL DEFAULT '0',
        goods_net_reversed TEXT NOT NULL DEFAULT '0',
        platform_comm_reversed TEXT NOT NULL DEFAULT '0',
        agent_comm_reversed TEXT NOT NULL DEFAULT '0',
        tax_breakdown_delta_json TEXT NOT NULL DEFAULT '{}',
        line_refunds_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'APPLIED',
        refunded_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, recorded_at, id)",
    """
    CREATE TABLE IF NOT EXISTS pending_refund_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT UNIQUE NOT NULL,
        refund_id TEXT UNIQUE NOT NULL,
        order_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, recorded_at, id)",
    """
    CREATE TABLE IF NOT EXISTS delivery_adjustments (
        adjustment_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        extra_rider_payout TEXT NOT NULL,
        platform_share TEXT NOT NULL,
        agent_share TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS disputes (
        dispute_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        merchant_id TEXT NOT NULL,
        agent_id TEXT,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        status TEXT NOT NULL DEFAULT 'OPEN',
        verdict TEXT,
        freeze_amount TEXT NOT NULL,
        current_frozen TEXT NOT NULL,
        penalty_total TEXT NOT NULL DEFAULT '0',
        reason TEXT NOT NULL DEFAULT '',
        opened_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        resolved_at TEXT,
        resolved_recorded_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency)",
    """
    CREATE TABLE IF NOT EXISTS value_added_charges (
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
        debt_incurred TEXT NOT NULL DEFAULT '0',
        period TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON value_added_charges(merchant_id, period, currency, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS debt_clawbacks (
        clawback_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        recovered_amount TEXT NOT NULL,
        remaining_debt TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        settled_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        adjusted_merchants_count INTEGER NOT NULL DEFAULT 0,
        adjustments_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
]

_DDL_ROUND3 = [
    """
    CREATE TABLE IF NOT EXISTS fx_rates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        base_currency TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        rate TEXT NOT NULL,
        spread_bps INTEGER NOT NULL DEFAULT 0,
        effective_date TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        UNIQUE(base_currency, quote_currency, effective_date, recorded_at)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fx_rates_lookup ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS store_transfers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    """,
    "CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from, recorded_at)",
    """
    CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id TEXT PRIMARY KEY,
        entity_id TEXT NOT NULL,
        country TEXT,
        amount TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        payout_currency TEXT NOT NULL,
        payout_decimals INTEGER NOT NULL DEFAULT 2,
        payout_amount TEXT NOT NULL,
        fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
        spread_bps INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'PENDING',
        bank_txn_id TEXT,
        return_id TEXT,
        requested_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        reconciled_at TEXT,
        returned_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_withdrawals_match ON withdrawals(entity_id, payout_currency, status, requested_at)",
    """
    CREATE TABLE IF NOT EXISTS bank_statement_batches (
        batch_id TEXT PRIMARY KEY,
        atomic INTEGER NOT NULL DEFAULT 1,
        recorded_at TEXT NOT NULL,
        results_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_statements (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        bank_txn_id TEXT UNIQUE NOT NULL,
        batch_id TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        paid_amount TEXT NOT NULL,
        bank_fee TEXT NOT NULL DEFAULT '0',
        paid_at TEXT NOT NULL,
        requested_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
        matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'UNMATCHED',
        recorded_at TEXT NOT NULL,
        matched_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_bank_stmt_unmatched ON bank_statements(status, entity_id, currency, id)",
    """
    CREATE TABLE IF NOT EXISTS bank_returns (
        return_id TEXT PRIMARY KEY,
        withdrawal_id TEXT NOT NULL,
        return_fee TEXT NOT NULL,
        currency TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        returned_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS closed_periods (
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        closed_at TEXT NOT NULL,
        entry_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (country, period)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rebate_recalculations (
        recalc_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        year INTEGER NOT NULL,
        recalculated_at TEXT NOT NULL,
        resolved_period TEXT NOT NULL,
        adjustments_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rebate_adjustment_history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recalc_id TEXT NOT NULL,
        country TEXT NOT NULL,
        year INTEGER NOT NULL,
        merchant_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        delta_merchant TEXT NOT NULL,
        delta_platform TEXT NOT NULL,
        delta_agent TEXT NOT NULL,
        resolved_period TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rebate_hist_lookup ON rebate_adjustment_history(country, year, merchant_id, currency)",
]

_ORDER_COLUMNS_ROUND2 = [
    ("contract_id_used", "TEXT"),
    ("resolved_coupons_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("line_settlements_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("coupon_platform_total", "TEXT NOT NULL DEFAULT '0'"),
    ("coupon_agent_total", "TEXT NOT NULL DEFAULT '0'"),
    ("coupon_merchant_total", "TEXT NOT NULL DEFAULT '0'"),
    ("customer_delivery_fee_settled", "TEXT NOT NULL DEFAULT '0'"),
    ("rider_settled_amount", "TEXT NOT NULL DEFAULT '0'"),
    ("platform_comm_settled", "TEXT NOT NULL DEFAULT '0'"),
    ("agent_comm_settled", "TEXT NOT NULL DEFAULT '0'"),
    ("comm_base_settled", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_customer_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_goods_net_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_delivery_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_tax_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_merchant_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_platform_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_agent_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_rider_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_p_comm_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_a_comm_total", "TEXT NOT NULL DEFAULT '0'"),
    ("refunded_tax_breakdown_json", "TEXT NOT NULL DEFAULT '{}'"),
]

_ORDER_COLUMNS_ROUND3 = [
    ("pending_owner_merchant_id", "TEXT"),
    ("pending_owner_agent_id", "TEXT"),
]

_LEDGER_COLUMNS_ROUND2_3 = [
    ("store_id", "TEXT"),
    ("comm_platform_delta", "TEXT NOT NULL DEFAULT '0'"),
    ("comm_agent_delta", "TEXT NOT NULL DEFAULT '0'"),
    ("country", "TEXT"),
    ("source_period", "TEXT"),
]

_BALANCE_COLUMNS_ROUND3 = [
    ("raw_settled_balance", "TEXT"),
]


def ensure_columns(conn: sqlite3.Connection, table: str, columns: list[tuple[str, str]]) -> set[str]:
    """幂等增量补齐列：若目标表缺少指定列则执行 ALTER TABLE ADD COLUMN，返回新增列名集合。"""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    added: set[str] = set()
    for col_name, col_def in columns:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_def}")
            added.add(col_name)
    return added


def init_or_migrate(conn: sqlite3.Connection) -> None:
    """初始化或在线平滑升级数据库表结构，全程不删除任何已有表与业务数据。"""
    for ddl in _DDL_ROUND1:
        conn.execute(ddl)
    for ddl in _DDL_ROUND2:
        conn.execute(ddl)
    for ddl in _DDL_ROUND3:
        conn.execute(ddl)

    ensure_columns(conn, "orders", _ORDER_COLUMNS_ROUND2 + _ORDER_COLUMNS_ROUND3)
    ensure_columns(conn, "ledger_entries", _LEDGER_COLUMNS_ROUND2_3)
    added_bal = ensure_columns(conn, "account_balances", _BALANCE_COLUMNS_ROUND3)

    # 无损回填既有账户行的 raw_settled_balance = settled_balance - debt_balance
    if "raw_settled_balance" in added_bal:
        rows = conn.execute(
            "SELECT entity_id, currency, settled_balance, debt_balance FROM account_balances WHERE raw_settled_balance IS NULL"
        ).fetchall()
        for r in rows:
            raw_s = Decimal(r["settled_balance"]) - Decimal(r["debt_balance"])
            conn.execute(
                "UPDATE account_balances SET raw_settled_balance = ? WHERE entity_id = ? AND currency = ?",
                (str(raw_s), r["entity_id"], r["currency"]),
            )

    conn.execute(
        "INSERT INTO schema_meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (SCHEMA_VERSION,),
    )
