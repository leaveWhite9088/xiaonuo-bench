# -*- coding: utf-8 -*-
"""非破坏性幂等数据库 Schema 初始化与在线增量迁表管理（R1 -> R2 -> R3 平滑升级）。"""
from __future__ import annotations

from decimal import Decimal
import json

from db import DatabaseManager
from money import ZERO, fmt_dec, to_dec

SCHEMA_VERSION = 3


def _existing_columns(conn, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(row["name"]) for row in rows}


def ensure_column(conn, table: str, column: str, definition: str) -> None:
    """若目标表缺少指定列，则在线执行 ALTER TABLE ... ADD COLUMN，不丢弃既有数据。"""
    if column not in _existing_columns(conn, table):
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition}')


def _create_base_tables(conn) -> None:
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
        CREATE TABLE IF NOT EXISTS id_sequences (
            name TEXT PRIMARY KEY,
            next_val INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS processed_events (
            event_id TEXT PRIMARY KEY,
            event_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            response_json TEXT,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS org_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            change_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            node_type TEXT NOT NULL,
            parent_id TEXT,
            country TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            metadata_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_status_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            status TEXT NOT NULL,
            reason TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rider_versions (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rider_id TEXT NOT NULL,
            agent_id TEXT NOT NULL,
            country TEXT NOT NULL,
            tier TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            UNIQUE(rider_id, effective_from_us, recorded_at_us)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rules (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_id TEXT NOT NULL UNIQUE,
            country TEXT NOT NULL,
            settlement_currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            effective_to TEXT,
            effective_to_us INTEGER,
            published_at TEXT NOT NULL,
            published_at_us INTEGER NOT NULL,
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
            lines_json TEXT NOT NULL,
            tax_charged TEXT,
            coupons_json TEXT NOT NULL,
            delivery_pricing_json TEXT NOT NULL,
            customer_paid TEXT NOT NULL,
            fx_rate TEXT,
            fx_rate_used TEXT,
            ordered_at TEXT NOT NULL,
            ordered_at_us INTEGER NOT NULL,
            create_recorded_at TEXT NOT NULL,
            create_recorded_at_us INTEGER NOT NULL,
            status TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            rule_id_used TEXT,
            merchant_id_at_occurrence TEXT,
            agent_id_at_occurrence TEXT,
            rider_tier_at_occurrence TEXT,
            goods_gross_amount TEXT,
            goods_net_amount TEXT,
            goods_tax_amount TEXT,
            tax_breakdown_json TEXT,
            settled_customer_paid TEXT,
            merchant_net TEXT,
            platform_net TEXT,
            agent_net TEXT,
            rider_net TEXT,
            tax_amount TEXT,
            occurred_at TEXT,
            occurred_at_us INTEGER,
            settled_recorded_at TEXT,
            settled_recorded_at_us INTEGER,
            settled_period TEXT,
            release_due_at TEXT,
            release_due_at_us INTEGER,
            released_at TEXT,
            released_at_us INTEGER,
            release_recorded_at TEXT,
            release_recorded_at_us INTEGER,
            release_id TEXT,
            cancel_stage TEXT,
            cancel_fault_party TEXT,
            final_event_id TEXT
        )
        """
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
            recorded_at_us INTEGER NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0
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
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            merchant_id TEXT,
            agent_id TEXT,
            rider_id TEXT,
            merchant_delta TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            tax_delta TEXT NOT NULL,
            customer_cash_delta TEXT NOT NULL,
            funds_stage TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            explanation TEXT NOT NULL,
            source_event_id TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS release_batches (
            release_id TEXT PRIMARY KEY,
            country TEXT NOT NULL,
            release_until TEXT NOT NULL,
            release_until_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            released_orders_count INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS settlement_release_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            release_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            merchant_id TEXT,
            agent_id TEXT,
            rider_id TEXT,
            merchant_delta TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            tax_delta TEXT NOT NULL,
            released_at TEXT NOT NULL,
            released_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            UNIQUE(release_id, order_id)
        )
        """
    )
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


def _create_round2_tables(conn) -> None:
    conn.execute(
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
            allowed_categories_json TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            effective_to TEXT,
            effective_to_us INTEGER,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS campaign_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            coupon_id TEXT,
            event_type TEXT NOT NULL,
            subsidy_amount TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            campaign_id TEXT NOT NULL,
            discount_amount TEXT NOT NULL,
            user_id TEXT,
            expires_at TEXT,
            expires_at_us INTEGER,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'ISSUED',
            used_order_id TEXT,
            used_at_us INTEGER
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_coupons (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id TEXT NOT NULL,
            coupon_id TEXT,
            campaign_id TEXT,
            discount_amount TEXT NOT NULL,
            platform_subsidy TEXT NOT NULL,
            agent_subsidy TEXT NOT NULL,
            merchant_discount TEXT NOT NULL,
            budget_consumed TEXT NOT NULL DEFAULT '0',
            allowed_categories_json TEXT NOT NULL,
            restored INTEGER NOT NULL DEFAULT 0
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
            commission_tiers_json TEXT NOT NULL,
            settlement_delay_days INTEGER,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            effective_to TEXT,
            effective_to_us INTEGER,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS order_refunds (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            refund_id TEXT NOT NULL UNIQUE,
            event_id TEXT NOT NULL UNIQUE,
            order_id TEXT NOT NULL,
            reason TEXT NOT NULL,
            status TEXT NOT NULL,
            refund_items_gross TEXT NOT NULL,
            refund_delivery_amount TEXT NOT NULL,
            refund_tax_amount TEXT NOT NULL,
            total_refund_to_customer TEXT NOT NULL,
            merchant_delta TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            tax_delta TEXT NOT NULL,
            goods_net_delta TEXT NOT NULL DEFAULT '0',
            tax_breakdown_json TEXT NOT NULL DEFAULT '{}',
            line_refunds_json TEXT NOT NULL DEFAULT '[]',
            fx_rate_used TEXT NOT NULL DEFAULT '1.0000',
            refunded_at TEXT NOT NULL,
            refunded_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            entry_id TEXT,
            pool_target TEXT NOT NULL
        )
        """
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
            recorded_at_us INTEGER NOT NULL,
            consumed INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS delivery_adjustments (
            adjustment_id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL,
            extra_rider_payout TEXT NOT NULL,
            platform_delta TEXT NOT NULL,
            agent_delta TEXT NOT NULL,
            rider_delta TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            occurred_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            reason TEXT NOT NULL,
            entry_id TEXT,
            pool_target TEXT NOT NULL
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
            currency TEXT NOT NULL,
            currency_decimals INTEGER NOT NULL,
            freeze_amount_initial TEXT NOT NULL,
            frozen_amount_current TEXT NOT NULL,
            status TEXT NOT NULL,
            verdict TEXT,
            penalty_total TEXT NOT NULL DEFAULT '0',
            merchant_penalty_ratio TEXT NOT NULL DEFAULT '1',
            opened_at TEXT NOT NULL,
            opened_at_us INTEGER NOT NULL,
            open_recorded_at TEXT NOT NULL,
            open_recorded_at_us INTEGER NOT NULL,
            resolved_at TEXT,
            resolved_at_us INTEGER,
            resolve_recorded_at TEXT,
            resolve_recorded_at_us INTEGER,
            resolve_event_id TEXT,
            reason TEXT NOT NULL,
            entry_id TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS dispute_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            dispute_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            frozen_delta TEXT NOT NULL,
            verdict TEXT,
            penalty_total TEXT,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS value_added_charges (
            charge_id TEXT PRIMARY KEY,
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
            occurred_at TEXT NOT NULL,
            occurred_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            period TEXT NOT NULL,
            entry_id TEXT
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
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL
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
            settled_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            result_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS account_pool_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            event_type TEXT NOT NULL,
            ref_id TEXT NOT NULL,
            pending_delta TEXT NOT NULL DEFAULT '0',
            settled_delta TEXT NOT NULL DEFAULT '0',
            frozen_delta TEXT NOT NULL DEFAULT '0',
            debt_delta TEXT NOT NULL DEFAULT '0',
            withdrawn_delta TEXT NOT NULL DEFAULT '0',
            pending_withdrawal_delta TEXT NOT NULL DEFAULT '0',
            recorded_at_us INTEGER NOT NULL
        )
        """
    )


def _create_round3_tables(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS fx_rates (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            base_currency TEXT NOT NULL,
            quote_currency TEXT NOT NULL,
            effective_date TEXT NOT NULL,
            rate TEXT NOT NULL,
            spread_bps TEXT NOT NULL DEFAULT '0',
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            UNIQUE(base_currency, quote_currency, effective_date, recorded_at_us)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS store_transfers (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            transfer_id TEXT NOT NULL UNIQUE,
            store_id TEXT NOT NULL,
            old_merchant_id TEXT,
            old_agent_id TEXT,
            new_merchant_id TEXT NOT NULL,
            new_agent_id TEXT,
            transfer_mode TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_from_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL
        )
        """
    )
    conn.execute(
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
            fx_rate_used TEXT NOT NULL,
            spread_bps_used TEXT NOT NULL DEFAULT '0',
            effective_rate TEXT NOT NULL,
            payout_amount TEXT NOT NULL,
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            requested_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            reconciled_at_us INTEGER,
            returned_at_us INTEGER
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
            currency_decimals INTEGER NOT NULL,
            paid_amount TEXT NOT NULL,
            bank_fee TEXT NOT NULL,
            paid_at TEXT NOT NULL,
            paid_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            withdrawal_ids_json TEXT NOT NULL,
            matched_withdrawal_ids_json TEXT NOT NULL,
            status TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bank_returns (
            return_id TEXT PRIMARY KEY,
            withdrawal_id TEXT NOT NULL,
            return_fee TEXT NOT NULL,
            reason TEXT NOT NULL,
            returned_at TEXT NOT NULL,
            returned_at_us INTEGER NOT NULL,
            recorded_at TEXT NOT NULL,
            recorded_at_us INTEGER NOT NULL,
            entry_id TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS closed_periods (
            country TEXT NOT NULL,
            period TEXT NOT NULL,
            closed_at TEXT NOT NULL,
            closed_at_us INTEGER NOT NULL,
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
            recalculated_at_us INTEGER NOT NULL,
            result_json TEXT NOT NULL
        )
        """
    )


def _upgrade_round3_columns(conn) -> None:
    for col, ddl in (
        ("pending_owner_merchant_id", "TEXT"),
        ("pending_owner_agent_id", "TEXT"),
    ):
        ensure_column(conn, "orders", col, ddl)

    for col, ddl in (
        ("country", "TEXT"),
        ("target_year", "INTEGER"),
        ("source_period", "TEXT"),
        ("rebate_paid_delta", "TEXT DEFAULT '0'"),
    ):
        ensure_column(conn, "ledger_entries", col, ddl)


def _backfill_round2_data_for_round3(conn) -> None:
    """补齐历史总账分录的 country 与 target_year，确保封账与跨期返点重算平滑衔接。"""
    rows = conn.execute(
        """
        SELECT l.entry_id, l.order_id, l.entry_type, l.period, l.merchant_id, l.country, l.target_year,
               o.country AS order_country, o.occurred_at AS order_occurred_at
        FROM ledger_entries l
        LEFT JOIN orders o ON o.order_id = l.order_id
        WHERE l.country IS NULL OR l.target_year IS NULL
        """
    ).fetchall()
    for r in rows:
        ccy_country = r["country"] or r["order_country"]
        if not ccy_country and r["merchant_id"]:
            orow = conn.execute(
                "SELECT country FROM org_versions WHERE node_id=? ORDER BY seq DESC LIMIT 1",
                (r["merchant_id"],),
            ).fetchone()
            if orow is not None:
                ccy_country = orow["country"]
        if not ccy_country and r["order_id"]:
            vrow = conn.execute(
                "SELECT country FROM value_added_charges WHERE charge_id=? LIMIT 1",
                (r["order_id"],),
            ).fetchone()
            if vrow is not None:
                ccy_country = vrow["country"]
        t_year = r["target_year"]
        if t_year is None:
            if r["order_occurred_at"]:
                t_year = int(str(r["order_occurred_at"])[:4])
            else:
                t_year = int(str(r["period"])[:4])
        conn.execute(
            "UPDATE ledger_entries SET country=COALESCE(country, ?), target_year=COALESCE(target_year, ?), source_period=COALESCE(source_period, period) WHERE entry_id=?",
            (ccy_country, t_year, r["entry_id"]),
        )


def _upgrade_round2_columns(conn) -> None:
    for col, ddl in (
        ("coupon_discount_total", "TEXT DEFAULT '0'"),
        ("coupon_platform_subsidy", "TEXT DEFAULT '0'"),
        ("coupon_agent_subsidy", "TEXT DEFAULT '0'"),
        ("coupon_merchant_discount", "TEXT DEFAULT '0'"),
        ("effective_commission_base", "TEXT"),
        ("platform_commission_amount", "TEXT"),
        ("agent_commission_amount", "TEXT"),
        ("contract_id_used", "TEXT"),
        ("delivery_subsidy_amount", "TEXT DEFAULT '0'"),
        ("line_snapshots_json", "TEXT DEFAULT '[]'"),
        ("refunded_goods_gross", "TEXT DEFAULT '0'"),
        ("refunded_goods_net", "TEXT DEFAULT '0'"),
        ("refunded_delivery", "TEXT DEFAULT '0'"),
        ("refunded_tax", "TEXT DEFAULT '0'"),
        ("refunded_total", "TEXT DEFAULT '0'"),
        ("refunded_merchant_delta", "TEXT DEFAULT '0'"),
        ("refunded_platform_delta", "TEXT DEFAULT '0'"),
        ("refunded_agent_delta", "TEXT DEFAULT '0'"),
        ("refunded_rider_delta", "TEXT DEFAULT '0'"),
        ("refunded_tax_delta", "TEXT DEFAULT '0'"),
        ("refunded_commission_base", "TEXT DEFAULT '0'"),
        ("refunded_platform_comm", "TEXT DEFAULT '0'"),
        ("refunded_agent_comm", "TEXT DEFAULT '0'"),
        ("refunded_platform_sub", "TEXT DEFAULT '0'"),
        ("refunded_agent_sub", "TEXT DEFAULT '0'"),
        ("line_refunds_map_json", "TEXT DEFAULT '{}'"),
    ):
        ensure_column(conn, "orders", col, ddl)

    for col, ddl in (
        ("goods_net_delta", "TEXT DEFAULT '0'"),
        ("platform_comm_delta", "TEXT DEFAULT '0'"),
        ("agent_comm_delta", "TEXT DEFAULT '0'"),
        ("commission_base_delta", "TEXT DEFAULT '0'"),
        ("tax_breakdown_json", "TEXT"),
        ("store_id", "TEXT"),
    ):
        ensure_column(conn, "ledger_entries", col, ddl)


def _d(raw) -> Decimal:
    return ZERO if raw is None or raw == "" else to_dec(raw, "migration_val")


def _backfill_round1_data_for_round2(conn) -> None:
    """将 R1 老库中已落盘的订单与总账字段无损回填至 R2 新增列与 account_pool_events。"""
    # 1. 回填 orders 上的佣金基数、纯佣金与配送补贴字段（仅补 NULL 行）
    legacy_orders = conn.execute(
        """
        SELECT order_id, delivery_pricing_json, goods_net_amount, platform_net, agent_net, rider_net
        FROM orders
        WHERE status IN ('COMPLETED', 'CANCELLED')
          AND effective_commission_base IS NULL
          AND goods_net_amount IS NOT NULL
        """
    ).fetchall()
    for row in legacy_orders:
        dp = json.loads(row["delivery_pricing_json"] or "{}")
        cust_deliv = _d(dp.get("customer_delivery_fee", "0"))
        rider_net = _d(row["rider_net"])
        deliv_sub = rider_net - cust_deliv
        plat_net = _d(row["platform_net"])
        plat_comm = plat_net + deliv_sub
        agent_comm = _d(row["agent_net"])
        goods_net = _d(row["goods_net_amount"])
        conn.execute(
            """
            UPDATE orders
            SET effective_commission_base=?,
                platform_commission_amount=?,
                agent_commission_amount=?,
                delivery_subsidy_amount=?
            WHERE order_id=?
            """,
            (
                fmt_dec(goods_net),
                fmt_dec(plat_comm),
                fmt_dec(agent_comm),
                fmt_dec(deliv_sub),
                row["order_id"],
            ),
        )

    # 2. 回填 ledger_entries 上的 store_id / tax_breakdown_json / commission 字段
    legacy_ledgers = conn.execute(
        """
        SELECT l.entry_id, l.order_id, l.entry_type, l.merchant_delta, l.platform_delta, l.agent_delta,
               o.store_id, o.tax_breakdown_json, o.effective_commission_base,
               o.platform_commission_amount, o.agent_commission_amount, o.goods_net_amount
        FROM ledger_entries l
        LEFT JOIN orders o ON o.order_id = l.order_id
        WHERE l.store_id IS NULL OR l.tax_breakdown_json IS NULL
        """
    ).fetchall()
    for row in legacy_ledgers:
        if row["entry_type"] in ("SETTLEMENT", "CANCEL_SETTLEMENT"):
            conn.execute(
                """
                UPDATE ledger_entries
                SET store_id=COALESCE(store_id, ?),
                    tax_breakdown_json=COALESCE(tax_breakdown_json, ?),
                    goods_net_delta=CASE WHEN goods_net_delta IS NULL OR goods_net_delta='0' THEN ? ELSE goods_net_delta END,
                    commission_base_delta=CASE WHEN commission_base_delta IS NULL OR commission_base_delta='0' THEN ? ELSE commission_base_delta END,
                    platform_comm_delta=CASE WHEN platform_comm_delta IS NULL OR platform_comm_delta='0' THEN ? ELSE platform_comm_delta END,
                    agent_comm_delta=CASE WHEN agent_comm_delta IS NULL OR agent_comm_delta='0' THEN ? ELSE agent_comm_delta END
                WHERE entry_id=?
                """,
                (
                    row["store_id"],
                    row["tax_breakdown_json"] or "{}",
                    fmt_dec(_d(row["goods_net_amount"])) if row["entry_type"] == "SETTLEMENT" else "0",
                    fmt_dec(_d(row["effective_commission_base"])) if row["entry_type"] == "SETTLEMENT" else "0",
                    fmt_dec(_d(row["platform_commission_amount"])) if row["entry_type"] == "SETTLEMENT" else fmt_dec(_d(row["platform_delta"])),
                    fmt_dec(_d(row["agent_commission_amount"])) if row["entry_type"] == "SETTLEMENT" else fmt_dec(_d(row["agent_delta"])),
                    row["entry_id"],
                ),
            )

    # 3. 若 account_pool_events 为空而 R1 已有流水，幂等回填全部历史资金池变动事件
    pe_cnt = int(conn.execute("SELECT COUNT(*) AS c FROM account_pool_events").fetchone()["c"])
    if pe_cnt == 0:
        lrows = conn.execute(
            """
            SELECT entry_id, currency, merchant_id, agent_id, rider_id,
                   merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
                   funds_stage, recorded_at_us
            FROM ledger_entries
            WHERE funds_stage='PENDING'
            ORDER BY seq ASC
            """
        ).fetchall()
        for r in lrows:
            for eid, val in (
                (r["merchant_id"], _d(r["merchant_delta"])),
                (r["agent_id"], _d(r["agent_delta"])),
                (r["rider_id"], _d(r["rider_delta"])),
                ("PLATFORM", _d(r["platform_delta"])),
                ("TAX", _d(r["tax_delta"])),
            ):
                if eid and val != ZERO:
                    conn.execute(
                        """
                        INSERT INTO account_pool_events(
                            entity_id, currency, event_type, ref_id, pending_delta, recorded_at_us
                        ) VALUES (?, ?, 'LEDGER_PENDING', ?, ?, ?)
                        """,
                        (eid, r["currency"], r["entry_id"], fmt_dec(val), int(r["recorded_at_us"])),
                    )
        rrows = conn.execute(
            """
            SELECT release_id, order_id, currency, merchant_id, agent_id, rider_id,
                   merchant_delta, platform_delta, agent_delta, rider_delta, tax_delta,
                   recorded_at_us
            FROM settlement_release_events
            ORDER BY seq ASC
            """
        ).fetchall()
        for r in rrows:
            ref = f"{r['release_id']}:{r['order_id']}"
            for eid, val in (
                (r["merchant_id"], _d(r["merchant_delta"])),
                (r["agent_id"], _d(r["agent_delta"])),
                (r["rider_id"], _d(r["rider_delta"])),
                ("PLATFORM", _d(r["platform_delta"])),
                ("TAX", _d(r["tax_delta"])),
            ):
                if eid and val != ZERO:
                    conn.execute(
                        """
                        INSERT INTO account_pool_events(
                            entity_id, currency, event_type, ref_id,
                            pending_delta, settled_delta, recorded_at_us
                        ) VALUES (?, ?, 'RELEASE', ?, ?, ?, ?)
                        """,
                        (eid, r["currency"], ref, fmt_dec(-val), fmt_dec(val), int(r["recorded_at_us"])),
                    )


def _create_indexes(conn) -> None:
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_org_node_time ON org_versions(node_id, effective_from_us, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_org_parent ON org_versions(parent_id, effective_from_us, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_store_status_time ON store_status_events(store_id, effective_from_us, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rider_time ON rider_versions(rider_id, effective_from_us, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rules_lookup ON rules(country, effective_from_us, published_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rules_currency ON rules(settlement_currency)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, status, funds_stage, release_due_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_merchant_release ON orders(merchant_id_at_occurrence, settlement_currency, funds_stage, release_due_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id_at_occurrence, status, settled_period)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id, ordered_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_events_order ON pending_order_events(order_id, consumed, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_order_rec ON ledger_entries(order_id, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_currency_rec ON ledger_entries(currency, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id, currency, period, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id, currency, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id, currency, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rel_evt_rec ON settlement_release_events(currency, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rel_evt_order ON settlement_release_events(order_id, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_campaign_evt_time ON campaign_events(campaign_id, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_order_coupons_order ON order_coupons(order_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id, target_type, effective_from_us, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_refunds_order ON order_refunds(order_id, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pending_refunds_order ON pending_refund_events(order_id, consumed, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, status)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dispute_evt_time ON dispute_events(dispute_id, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_vas_merchant_period ON value_added_charges(merchant_id, period, currency, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pool_evt_entity ON account_pool_events(entity_id, currency, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_fx_lookup ON fx_rates(base_currency, quote_currency, effective_date, recorded_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_transfers_store ON store_transfers(store_id, effective_from_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_wd_entity_status ON withdrawals(entity_id, payout_currency, status, requested_at_us, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_stmt_entity_status ON bank_statements(entity_id, currency, status, seq)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_country_period ON ledger_entries(country, period, recorded_at_us)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_target_year ON ledger_entries(merchant_id, currency, target_year)"
    )


def ensure_schema(db: DatabaseManager) -> None:
    """在单事务中幂等初始化表结构、执行 R1 -> R2 -> R3 在线增量迁表与历史数据回填。"""
    with db._init_lock:
        with db.transaction(immediate=True) as conn:
            _create_base_tables(conn)
            _create_round2_tables(conn)
            _create_round3_tables(conn)
            _upgrade_round2_columns(conn)
            _upgrade_round3_columns(conn)
            _create_indexes(conn)
            row = conn.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
            prev_ver = int(row["value"]) if row is not None else 0
            if prev_ver < 2:
                _backfill_round1_data_for_round2(conn)
            if prev_ver < 3:
                _backfill_round2_data_for_round3(conn)
            conn.execute(
                "INSERT INTO id_sequences(name, next_val) VALUES('ledger_entry', 1) ON CONFLICT(name) DO NOTHING"
            )
            conn.execute(
                """
                INSERT INTO schema_meta(key, value) VALUES('schema_version', ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (str(SCHEMA_VERSION),),
            )


def next_sequence(conn, name: str) -> int:
    row = conn.execute("SELECT next_val FROM id_sequences WHERE name=?", (name,)).fetchone()
    if row is None:
        conn.execute("INSERT INTO id_sequences(name, next_val) VALUES(?, 2)", (name,))
        return 1
    val = int(row["next_val"])
    conn.execute("UPDATE id_sequences SET next_val=? WHERE name=?", (val + 1, name))
    return val
