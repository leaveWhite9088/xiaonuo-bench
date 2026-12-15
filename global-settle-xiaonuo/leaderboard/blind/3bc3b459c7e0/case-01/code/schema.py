# -*- coding: utf-8 -*-
"""SQLite 表结构与幂等在线迁移。

设计原则（贯穿三轮）：
1. 只用 CREATE TABLE IF NOT EXISTS / CREATE INDEX IF NOT EXISTS 建新表；
2. 老表扩列一律走 ensure_column() -> PRAGMA table_info + ALTER TABLE ADD COLUMN；
3. 绝不 DROP / 重建任何承载线上业务数据的表，保证 Round1 老库可被 Round2/3 平滑接管。
"""
from __future__ import annotations

SCHEMA_VERSION = 3


def _table_exists(conn, name: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone()
    return row is not None


def table_columns(conn, table: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return {str(r[1]) for r in rows}


def ensure_column(conn, table: str, column: str, ddl: str) -> None:
    """幂等扩列：老库缺列时 ALTER TABLE ADD COLUMN，已有则跳过。"""
    if not _table_exists(conn, table):
        return
    if column not in table_columns(conn, table):
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN {ddl}')


def init_schema(db_manager) -> None:
    with db_manager.transaction() as conn:
        statements = [
            """CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS org_changes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                change_id TEXT NOT NULL UNIQUE,
                node_id TEXT NOT NULL,
                node_type TEXT NOT NULL,
                parent_id TEXT,
                country TEXT,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            )""",
            """CREATE INDEX IF NOT EXISTS idx_org_changes_node
                ON org_changes(node_id, effective_from, id)""",
            """CREATE TABLE IF NOT EXISTS store_status_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                store_id TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_store_status_store
                ON store_status_events(store_id, effective_from, id)""",
            """CREATE TABLE IF NOT EXISTS riders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rider_id TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                country TEXT,
                tier TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_riders_rider
                ON riders(rider_id, effective_from, id)""",
            """CREATE TABLE IF NOT EXISTS rules (
                rule_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                settlement_currency TEXT NOT NULL,
                currency_decimals INTEGER NOT NULL,
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                published_at TEXT NOT NULL,
                tax_mode TEXT NOT NULL,
                default_tax_rate TEXT NOT NULL,
                category_tax_rates TEXT NOT NULL DEFAULT '{}',
                settlement_delay_days INTEGER NOT NULL DEFAULT 0,
                commission_tiers TEXT NOT NULL DEFAULT '[]',
                annual_rebate_tiers TEXT NOT NULL DEFAULT '[]',
                ext_config TEXT NOT NULL DEFAULT '{}',
                created_seq INTEGER
            )""",
            """CREATE INDEX IF NOT EXISTS idx_rules_country
                ON rules(country, effective_from, published_at)""",
            """CREATE TABLE IF NOT EXISTS orders (
                order_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                channel TEXT,
                country TEXT NOT NULL,
                store_id TEXT NOT NULL,
                rider_id TEXT,
                order_currency TEXT,
                lines TEXT NOT NULL,
                tax_charged TEXT,
                coupons TEXT NOT NULL DEFAULT '[]',
                delivery_pricing TEXT NOT NULL,
                customer_paid TEXT NOT NULL,
                fx_rate TEXT,
                ordered_at TEXT NOT NULL,
                recorded_at TEXT,
                status TEXT NOT NULL,
                completed_at TEXT,
                cancelled_at TEXT,
                cancel_stage TEXT,
                cancel_fault TEXT,
                rule_id TEXT,
                rule_snapshot TEXT,
                settlement_delay_days INTEGER NOT NULL DEFAULT 0,
                settlement_currency TEXT,
                currency_decimals INTEGER,
                fx_rate_used TEXT,
                splits TEXT,
                tax_breakdown TEXT,
                gmv_net_minor INTEGER NOT NULL DEFAULT 0,
                coupon_breakdown TEXT,
                refunded_total TEXT NOT NULL DEFAULT '0',
                merchant_id_at_occurrence TEXT,
                agent_id_at_occurrence TEXT,
                business_time TEXT,
                funds_stage TEXT NOT NULL DEFAULT 'NONE',
                release_id TEXT,
                created_seq INTEGER
            )""",
            """CREATE INDEX IF NOT EXISTS idx_orders_store
                ON orders(store_id, status, completed_at)""",
            """CREATE INDEX IF NOT EXISTS idx_orders_merchant_month
                ON orders(merchant_id_at_occurrence, status, completed_at)""",
            """CREATE TABLE IF NOT EXISTS order_events (
                event_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                occurred_at TEXT,
                recorded_at TEXT,
                status TEXT NOT NULL DEFAULT 'PENDING',
                response TEXT,
                error TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_order_events_order
                ON order_events(order_id, status, occurred_at)""",
            """CREATE TABLE IF NOT EXISTS ledger_entries (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id TEXT NOT NULL UNIQUE,
                order_id TEXT NOT NULL,
                entry_type TEXT NOT NULL,
                period TEXT,
                currency TEXT NOT NULL,
                merchant_id TEXT,
                agent_id TEXT,
                rider_id TEXT,
                merchant_delta TEXT NOT NULL DEFAULT '0',
                platform_delta TEXT NOT NULL DEFAULT '0',
                agent_delta TEXT NOT NULL DEFAULT '0',
                rider_delta TEXT NOT NULL DEFAULT '0',
                tax_delta TEXT NOT NULL DEFAULT '0',
                customer_cash_delta TEXT NOT NULL DEFAULT '0',
                occurred_at TEXT,
                recorded_at TEXT,
                explanation TEXT,
                extra TEXT NOT NULL DEFAULT '{}'
            )""",
            """CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, seq)""",
            """CREATE TABLE IF NOT EXISTS accounts (
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                pending_balance TEXT NOT NULL DEFAULT '0',
                settled_balance TEXT NOT NULL DEFAULT '0',
                frozen_balance TEXT NOT NULL DEFAULT '0',
                debt_balance TEXT NOT NULL DEFAULT '0',
                withdrawn_total TEXT NOT NULL DEFAULT '0',
                pending_withdrawal TEXT NOT NULL DEFAULT '0',
                updated_at TEXT,
                PRIMARY KEY (entity_id, currency)
            )""",
            """CREATE TABLE IF NOT EXISTS account_movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                bucket TEXT NOT NULL,
                delta TEXT NOT NULL,
                order_id TEXT,
                entry_id TEXT,
                release_id TEXT,
                movement_type TEXT,
                occurred_at TEXT,
                recorded_at TEXT,
                note TEXT
            )""",
            """CREATE INDEX IF NOT EXISTS idx_movements_entity
                ON account_movements(entity_id, currency, bucket, id)""",
            """CREATE TABLE IF NOT EXISTS settlement_releases (
                release_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                release_until TEXT NOT NULL,
                recorded_at TEXT,
                released_orders_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS refunds (
                refund_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                order_id TEXT NOT NULL,
                amount TEXT NOT NULL DEFAULT '0',
                reason TEXT,
                fault_party TEXT,
                stage TEXT,
                status TEXT NOT NULL DEFAULT 'PROCESSED',
                splits TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS withdrawals (
                withdrawal_id TEXT PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                amount TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL,
                completed_at TEXT
            )""",
            # ---------------- Round 2 ----------------
            """CREATE TABLE IF NOT EXISTS campaigns (
                campaign_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                currency TEXT NOT NULL,
                budget_cap TEXT NOT NULL,
                budget_used TEXT NOT NULL DEFAULT '0',
                platform_ratio TEXT NOT NULL,
                agent_ratio TEXT NOT NULL DEFAULT '0',
                merchant_ratio TEXT NOT NULL DEFAULT '0',
                min_order_amount TEXT NOT NULL DEFAULT '0',
                allowed_categories TEXT,
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                recorded_at TEXT,
                created_seq INTEGER
            )""",
            """CREATE TABLE IF NOT EXISTS coupons (
                coupon_id TEXT PRIMARY KEY,
                campaign_id TEXT,
                discount_amount TEXT NOT NULL,
                user_id TEXT,
                expires_at TEXT,
                recorded_at TEXT,
                status TEXT NOT NULL DEFAULT 'ISSUED',
                used_order_id TEXT,
                used_at TEXT,
                created_seq INTEGER
            )""",
            """CREATE TABLE IF NOT EXISTS campaign_usages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                coupon_id TEXT,
                used_amount TEXT NOT NULL,
                refunded INTEGER NOT NULL DEFAULT 0,
                refunded_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_campaign_usages ON campaign_usages(campaign_id, order_id)""",
            """CREATE TABLE IF NOT EXISTS contracts (
                contract_id TEXT PRIMARY KEY,
                target_id TEXT NOT NULL,
                target_type TEXT NOT NULL,
                commission_tiers TEXT,
                settlement_delay_days INTEGER,
                effective_from TEXT NOT NULL,
                effective_to TEXT,
                recorded_at TEXT,
                created_seq INTEGER
            )""",
            """CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id, target_type, effective_from)""",
            """CREATE TABLE IF NOT EXISTS refund_line_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                refund_id TEXT NOT NULL,
                line_id TEXT,
                refund_amount TEXT NOT NULL,
                net_amount TEXT NOT NULL DEFAULT '0',
                tax_amount TEXT NOT NULL DEFAULT '0'
            )""",
            """CREATE TABLE IF NOT EXISTS delivery_adjustments (
                adjustment_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                extra_rider_payout TEXT NOT NULL,
                platform_share_ratio TEXT NOT NULL,
                agent_share_ratio TEXT NOT NULL,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'APPLIED',
                created_at TEXT NOT NULL,
                response TEXT
            )""",
            """CREATE TABLE IF NOT EXISTS disputes (
                dispute_id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                merchant_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                freeze_amount TEXT NOT NULL,
                reason TEXT,
                status TEXT NOT NULL DEFAULT 'OPEN',
                verdict TEXT,
                penalty_total TEXT,
                merchant_penalty_ratio TEXT,
                opened_at TEXT,
                resolved_at TEXT,
                recorded_at TEXT,
                resolve_event_id TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS value_added_charges (
                charge_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                country TEXT,
                currency TEXT NOT NULL,
                service_type TEXT,
                amount_ex_tax TEXT NOT NULL,
                tax_rate TEXT NOT NULL,
                tax_amount TEXT NOT NULL,
                total_charged TEXT NOT NULL,
                occurred_at TEXT,
                recorded_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS debt_clawbacks (
                clawback_id TEXT PRIMARY KEY,
                merchant_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                recovered_amount TEXT NOT NULL,
                remaining_debt TEXT NOT NULL,
                recorded_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS period_settlements (
                settlement_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                period TEXT NOT NULL,
                settled_at TEXT,
                recorded_at TEXT,
                adjustments TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )""",
            # ---------------- Round 3 ----------------
            """CREATE TABLE IF NOT EXISTS fx_rates (
                base_currency TEXT NOT NULL,
                quote_currency TEXT NOT NULL,
                effective_date TEXT NOT NULL,
                rate TEXT NOT NULL,
                spread_bps INTEGER NOT NULL DEFAULT 0,
                recorded_at TEXT,
                created_seq INTEGER,
                PRIMARY KEY (base_currency, quote_currency, effective_date)
            )""",
            """CREATE TABLE IF NOT EXISTS store_transfers (
                transfer_id TEXT PRIMARY KEY,
                store_id TEXT NOT NULL,
                old_merchant_id TEXT,
                old_agent_id TEXT,
                new_merchant_id TEXT NOT NULL,
                new_agent_id TEXT,
                transfer_mode TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                recorded_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS bank_batches (
                batch_id TEXT PRIMARY KEY,
                atomic INTEGER NOT NULL DEFAULT 1,
                recorded_at TEXT,
                results TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS bank_statements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id TEXT NOT NULL,
                bank_txn_id TEXT NOT NULL UNIQUE,
                entity_id TEXT NOT NULL,
                currency TEXT NOT NULL,
                paid_amount TEXT NOT NULL,
                bank_fee TEXT NOT NULL DEFAULT '0',
                paid_at TEXT,
                requested_ids TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL,
                matched_ids TEXT NOT NULL DEFAULT '[]',
                recorded_at TEXT,
                created_at TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_bank_stmt_entity ON bank_statements(entity_id, currency, status)""",
            """CREATE TABLE IF NOT EXISTS bank_returns (
                return_id TEXT PRIMARY KEY,
                withdrawal_id TEXT NOT NULL,
                return_fee TEXT NOT NULL,
                reason TEXT,
                returned_at TEXT,
                recorded_at TEXT,
                status TEXT NOT NULL DEFAULT 'RETURNED',
                created_at TEXT NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS closed_periods (
                country TEXT NOT NULL,
                period TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                entry_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (country, period)
            )""",
            """CREATE TABLE IF NOT EXISTS rebate_recalculations (
                recalc_id TEXT PRIMARY KEY,
                country TEXT NOT NULL,
                year INTEGER NOT NULL,
                resolved_period TEXT NOT NULL,
                recalculated_at TEXT,
                adjustments TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            )""",
        ]
        for sql in statements:
            conn.execute(sql)
        # 老库补列（Round1 -> Round2 非破坏性在线迁移，未来轮次继续在此追加）
        order_columns = [
            ("line_details", "line_details TEXT"),
            ("coupon_specs", "coupon_specs TEXT NOT NULL DEFAULT '[]'"),
            ("settlement_delay_days", "settlement_delay_days INTEGER NOT NULL DEFAULT 0"),
            ("goods_gross_original", "goods_gross_original TEXT"),
            ("goods_net_original", "goods_net_original TEXT"),
            ("tax_total_original", "tax_total_original TEXT"),
            ("discount_total_original", "discount_total_original TEXT NOT NULL DEFAULT '0'"),
            ("platform_commission_original", "platform_commission_original TEXT NOT NULL DEFAULT '0'"),
            ("agent_commission_original", "agent_commission_original TEXT NOT NULL DEFAULT '0'"),
            ("platform_delivery_original", "platform_delivery_original TEXT NOT NULL DEFAULT '0'"),
            ("platform_subsidy_original", "platform_subsidy_original TEXT NOT NULL DEFAULT '0'"),
            ("agent_subsidy_original", "agent_subsidy_original TEXT NOT NULL DEFAULT '0'"),
            ("merchant_discount_original", "merchant_discount_original TEXT NOT NULL DEFAULT '0'"),
            ("customer_delivery_fee_original", "customer_delivery_fee_original TEXT NOT NULL DEFAULT '0'"),
            ("rider_net_original", "rider_net_original TEXT NOT NULL DEFAULT '0'"),
            ("refunded_items_total", "refunded_items_total TEXT NOT NULL DEFAULT '0'"),
            ("refunded_delivery_total", "refunded_delivery_total TEXT NOT NULL DEFAULT '0'"),
            ("refunded_tax_total", "refunded_tax_total TEXT NOT NULL DEFAULT '0'"),
            ("refunded_platform_commission", "refunded_platform_commission TEXT NOT NULL DEFAULT '0'"),
            ("refunded_agent_commission", "refunded_agent_commission TEXT NOT NULL DEFAULT '0'"),
            ("refunded_net_total", "refunded_net_total TEXT NOT NULL DEFAULT '0'"),
            ("refunded_gmv_net", "refunded_gmv_net TEXT NOT NULL DEFAULT '0'"),
            ("contract_id", "contract_id TEXT"),
        ]
        for column, ddl in order_columns:
            ensure_column(conn, "orders", column, ddl)
        refund_columns = [
            ("payload", "payload TEXT"),
            ("items_refund", "items_refund TEXT NOT NULL DEFAULT '0'"),
            ("delivery_refund", "delivery_refund TEXT NOT NULL DEFAULT '0'"),
            ("tax_refund", "tax_refund TEXT NOT NULL DEFAULT '0'"),
            ("line_refunds", "line_refunds TEXT NOT NULL DEFAULT '[]'"),
            ("tax_breakdown", "tax_breakdown TEXT NOT NULL DEFAULT '{}'"),
            ("platform_delta", "platform_delta TEXT NOT NULL DEFAULT '0'"),
            ("agent_delta", "agent_delta TEXT NOT NULL DEFAULT '0'"),
            ("merchant_delta", "merchant_delta TEXT NOT NULL DEFAULT '0'"),
            ("rider_delta", "rider_delta TEXT NOT NULL DEFAULT '0'"),
            ("customer_delta", "customer_delta TEXT NOT NULL DEFAULT '0'"),
            ("applied_at", "applied_at TEXT"),
            ("response", "response TEXT"),
            ("reason_detail", "reason_detail TEXT"),
        ]
        for column, ddl in refund_columns:
            ensure_column(conn, "refunds", column, ddl)
        for column, ddl in [
            ("assume_merchant_id", "assume_merchant_id TEXT"),
            ("assume_agent_id", "assume_agent_id TEXT"),
            ("assume_effective_from", "assume_effective_from TEXT"),
        ]:
            ensure_column(conn, "orders", column, ddl)
        for column, ddl in [
            ("payout_currency", "payout_currency TEXT"),
            ("payout_amount", "payout_amount TEXT"),
            ("requested_at", "requested_at TEXT"),
            ("recorded_at", "recorded_at TEXT"),
            ("bank_txn_id", "bank_txn_id TEXT"),
            ("return_id", "return_id TEXT"),
        ]:
            ensure_column(conn, "withdrawals", column, ddl)
        had_country = "country" in table_columns(conn, "ledger_entries")
        ensure_column(conn, "ledger_entries", "country", "country TEXT")
        if not had_country:
            # 老账本回填国家：订单类分录取订单国家；无订单分录按商家组织归属国家
            conn.execute(
                "UPDATE ledger_entries SET country=(SELECT o.country FROM orders o "
                "WHERE o.order_id=ledger_entries.order_id) WHERE (country IS NULL OR country='') "
                "AND order_id IS NOT NULL AND order_id!=''"
            )
            conn.execute(
                "UPDATE ledger_entries SET country=(SELECT oc.country FROM org_changes oc "
                "WHERE oc.node_id=ledger_entries.merchant_id ORDER BY oc.effective_from DESC, oc.id DESC LIMIT 1) "
                "WHERE (country IS NULL OR country='') AND merchant_id IS NOT NULL"
            )
        # 老订单回填担保天数：从各自下单时的规则快照读取，避免旧库升级后担保期变成 0
        import json as _json
        rows = conn.execute(
            "SELECT order_id, rule_snapshot FROM orders WHERE settlement_delay_days=0 "
            "AND rule_snapshot IS NOT NULL AND rule_snapshot != ''"
        ).fetchall()
        for row in rows:
            try:
                snap = _json.loads(row["rule_snapshot"])
                delay = int(snap.get("settlement_delay_days") or 0)
            except Exception:
                delay = 0
            if delay > 0:
                conn.execute("UPDATE orders SET settlement_delay_days=? WHERE order_id=?",
                             (delay, row["order_id"]))
        conn.execute(
            "INSERT OR REPLACE INTO schema_meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
