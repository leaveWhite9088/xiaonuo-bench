# -*- coding: utf-8 -*-
"""SQLite 表结构定义与非破坏性在线平滑升级模块（Round 2 增量演进）。"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal

from money import ZERO, fmt, fmt_rate, quantize, to_dec

SCHEMA_VERSION = 3


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(r[1]) for r in rows}


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """幂等增加缺失列，绝不删表清空已有数据。"""
    cols = _table_columns(conn, table)
    if cols and column not in cols:
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}')


def _backfill_r1_columns(conn: sqlite3.Connection) -> None:
    """为从第 1 轮在线升级过来的历史订单与账本回填抽成基数与原始佣金字段（幂等）。"""
    rows = conn.execute(
        """
        SELECT order_id, goods_net, agent_net, commission_rate_platform, commission_rate_agent,
               currency_decimals, status
        FROM orders
        WHERE commission_base_net = '0' AND goods_net != '0'
        """
    ).fetchall()
    for r in rows:
        dec = int(r["currency_decimals"])
        gnet = to_dec(r["goods_net"])
        p_rate = to_dec(r["commission_rate_platform"])
        a_rate = to_dec(r["commission_rate_agent"])
        p_comm = quantize(gnet * p_rate, dec) if r["status"] == "COMPLETED" else ZERO
        a_comm = to_dec(r["agent_net"]) if r["status"] == "COMPLETED" else ZERO
        conn.execute(
            """
            UPDATE orders SET
                commission_base_net = ?,
                platform_commission_raw = ?,
                agent_commission_raw = ?
            WHERE order_id = ?
            """,
            (fmt(gnet, dec), fmt(p_comm, dec), fmt(a_comm, dec), r["order_id"]),
        )
        if r["status"] == "COMPLETED":
            conn.execute(
                """
                UPDATE ledger_entries SET
                    commission_base_delta = ?,
                    platform_comm_delta = ?,
                    agent_comm_delta = ?
                WHERE order_id = ? AND entry_type = 'SETTLEMENT' AND commission_base_delta = '0'
                """,
                (fmt(gnet, dec), fmt(p_comm, dec), fmt(a_comm, dec), r["order_id"]),
            )

    # 回填 order_lines 的有效净额/税额/含税额，支持老单发起新部分退款
    conn.execute(
        """
        UPDATE order_lines SET
            effective_gross = line_gross,
            effective_net = line_net,
            effective_tax = line_tax
        WHERE effective_gross IS NULL
        """
    )


def init_schema(conn: sqlite3.Connection) -> None:
    """创建或平滑升级当前轮次所需的全部表与索引（绝不 DROP 已有业务表）。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS org_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT UNIQUE NOT NULL,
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_node_time ON org_events(node_id, effective_from, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_org_parent ON org_events(parent_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_status_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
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
        "CREATE INDEX IF NOT EXISTS idx_store_status_time ON store_status_events(store_id, effective_from, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rider_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_key TEXT UNIQUE NOT NULL,
            rider_id TEXT NOT NULL,
            agent_id TEXT,
            country TEXT,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rider_time ON rider_events(rider_id, effective_from, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT UNIQUE NOT NULL,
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
            category_tax_rates_json TEXT NOT NULL,
            settlement_delay_days INTEGER NOT NULL,
            commission_tiers_json TEXT NOT NULL,
            annual_rebate_tiers_json TEXT NOT NULL,
            ext_config_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rules_country_time ON rules(country, effective_from, published_at)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_currency ON rules(settlement_currency)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            create_event_id TEXT,
            channel TEXT NOT NULL DEFAULT 'APP',
            country TEXT NOT NULL,
            store_id TEXT NOT NULL,
            merchant_id_at_occurrence TEXT NOT NULL,
            agent_id_at_occurrence TEXT NOT NULL,
            rider_id TEXT,
            order_currency TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            fx_rate_used TEXT NOT NULL,
            rule_id_used TEXT,
            tax_mode TEXT,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            goods_gross TEXT NOT NULL,
            goods_net TEXT NOT NULL,
            tax_amount TEXT NOT NULL,
            tax_breakdown_json TEXT NOT NULL,
            delivery_pricing_json TEXT NOT NULL,
            customer_paid_raw TEXT NOT NULL,
            customer_paid_settled TEXT NOT NULL,
            merchant_net TEXT NOT NULL,
            platform_net TEXT NOT NULL,
            agent_net TEXT NOT NULL,
            rider_net TEXT NOT NULL,
            commission_rate_platform TEXT NOT NULL DEFAULT '0',
            commission_rate_agent TEXT NOT NULL DEFAULT '0',
            settlement_delay_days INTEGER NOT NULL DEFAULT 0,
            ordered_at TEXT NOT NULL,
            ordered_at_raw TEXT NOT NULL,
            completed_at TEXT,
            completed_at_raw TEXT,
            cancelled_at TEXT,
            cancelled_at_raw TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            release_eligible_at TEXT,
            released_at TEXT,
            release_id TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            finalized_recorded_at TEXT,
            period TEXT,
            raw_payload_json TEXT NOT NULL
        )
        """
    )
    # Round 2 在线平滑增列（兼容 R1 老库）
    ensure_column(conn, "orders", "coupon_discount_total", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "coupon_platform_share", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "coupon_agent_share", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "coupon_merchant_share", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "coupons_json", "TEXT NOT NULL DEFAULT '[]'")
    ensure_column(conn, "orders", "commission_base_net", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "platform_commission_raw", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "agent_commission_raw", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_total", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_items_gross", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_items_net", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_delivery", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "refunded_tax", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "contract_id_used", "TEXT")
    ensure_column(conn, "orders", "delivery_subsidy", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "orders", "beneficiary_merchant_id", "TEXT")
    ensure_column(conn, "orders", "beneficiary_agent_id", "TEXT")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_merch_period ON orders(merchant_id_at_occurrence, country, status, period)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, release_eligible_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            line_id TEXT NOT NULL,
            sku TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL,
            unit_price TEXT NOT NULL,
            qty TEXT NOT NULL,
            line_gross TEXT NOT NULL,
            line_net TEXT NOT NULL,
            line_tax TEXT NOT NULL,
            tax_rate TEXT NOT NULL,
            UNIQUE(order_id, line_id)
        )
        """
    )
    ensure_column(conn, "order_lines", "discount_total", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "order_lines", "discount_merchant", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "order_lines", "discount_platform", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "order_lines", "discount_agent", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "order_lines", "effective_gross", "TEXT")
    ensure_column(conn, "order_lines", "effective_net", "TEXT")
    ensure_column(conn, "order_lines", "effective_tax", "TEXT")
    ensure_column(conn, "order_lines", "refunded_gross", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "order_lines", "refunded_net", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "order_lines", "refunded_tax", "TEXT NOT NULL DEFAULT '0'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_order_lines_order ON order_lines(order_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            order_id TEXT,
            recorded_at TEXT NOT NULL,
            result_json TEXT NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS staged_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT UNIQUE NOT NULL,
            order_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            processed INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_staged_order ON staged_events(order_id, processed, occurred_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS releases (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            released_orders_count INTEGER NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
            funds_pool TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            explanation TEXT NOT NULL,
            release_id TEXT,
            released_at TEXT,
            meta_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    ensure_column(conn, "ledger_entries", "ref_id", "TEXT")
    ensure_column(conn, "ledger_entries", "commission_base_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "platform_comm_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "agent_comm_delta", "TEXT NOT NULL DEFAULT '0'")
    ensure_column(conn, "ledger_entries", "rebate_year", "INTEGER")
    ensure_column(conn, "ledger_entries", "rebate_delta", "TEXT NOT NULL DEFAULT '0'")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_merch_ccy ON ledger_entries(merchant_id, currency, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_agent_ccy ON ledger_entries(agent_id, currency, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_rider_ccy ON ledger_entries(rider_id, currency, recorded_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_period_country ON ledger_entries(country, currency, period)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_merch_period ON ledger_entries(merchant_id, country, period)"
    )

    # -------------------- Round 2 新增表 --------------------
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
        CREATE TABLE IF NOT EXISTS campaign_usages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            coupon_id TEXT,
            amount TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT 'ORDER_APPLY',
            recorded_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage_cid ON campaign_usages(campaign_id, recorded_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_camp_usage_oid ON campaign_usages(order_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT,
            expires_at TEXT,
            expires_at_raw TEXT,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_coupons_order ON coupons(used_order_id)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS contract_overrides (
            contract_id TEXT PRIMARY KEY,
            target_id TEXT NOT NULL,
            target_type TEXT NOT NULL,
            commission_tiers_json TEXT NOT NULL,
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
        "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contract_overrides(target_type, target_id, effective_from)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS refunds (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT UNIQUE NOT NULL,
            event_id TEXT,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            items_gross TEXT NOT NULL,
            items_net TEXT NOT NULL,
            delivery_amount TEXT NOT NULL,
            tax_amount TEXT NOT NULL,
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            total_refund_to_customer TEXT NOT NULL,
            status TEXT NOT NULL,
            refunded_at TEXT NOT NULL,
            refunded_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            splits_json TEXT NOT NULL DEFAULT '{}'
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, recorded_at)")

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
            agent_id TEXT NOT NULL DEFAULT '',
            currency TEXT NOT NULL,
            freeze_amount TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'OPEN',
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT NOT NULL DEFAULT '1',
            opened_at TEXT NOT NULL,
            opened_at_raw TEXT NOT NULL,
            opened_recorded_at TEXT NOT NULL,
            resolved_at TEXT,
            resolved_at_raw TEXT,
            resolved_recorded_at TEXT
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, status)")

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
            result_json TEXT NOT NULL
        )
        """
    )

    # -------------------- Round 3 新增表 --------------------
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
            recorded_at_raw TEXT NOT NULL,
            UNIQUE(base_currency, quote_currency, effective_date, recorded_at)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fx_pair_date ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_transfers (
            transfer_id TEXT PRIMARY KEY,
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
    conn.execute("CREATE INDEX IF NOT EXISTS idx_transfers_store ON store_transfers(store_id, effective_from)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS withdrawals (
            withdrawal_id TEXT PRIMARY KEY,
            entity_id TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            amount TEXT NOT NULL,
            currency TEXT NOT NULL,
            payout_currency TEXT NOT NULL,
            payout_amount TEXT NOT NULL,
            fx_rate_used TEXT NOT NULL,
            spread_bps_used INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'PENDING',
            requested_at TEXT NOT NULL,
            requested_at_raw TEXT NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL,
            reconciled_at TEXT,
            returned_at TEXT,
            return_id TEXT,
            return_fee TEXT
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
        CREATE TABLE IF NOT EXISTS bank_statements (
            bank_txn_id TEXT PRIMARY KEY,
            batch_id TEXT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            paid_at_raw TEXT NOT NULL,
            requested_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            matched_withdrawal_ids_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'UNMATCHED',
            recorded_at TEXT NOT NULL,
            recorded_at_raw TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_bank_stmt_status ON bank_statements(entity_id, currency, status)"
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
            resolved_period TEXT NOT NULL,
            recalculated_at TEXT NOT NULL,
            result_json TEXT NOT NULL
        )
        """
    )

    _backfill_r1_columns(conn)

    conn.execute(
        """
        INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(SCHEMA_VERSION),),
    )
