# -*- coding: utf-8 -*-
"""在线平滑迁移：版本化迁移序列 + 幂等建表/加列，绝不 DROP 已有数据。

约定：每个轮次新增的表/列只写进各自的迁移函数；启动时按 schema_version 依次补齐。
"""
from __future__ import annotations


def ensure_column(conn, table: str, column: str, ddl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def _m1_round1(conn) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS org_versions(
        id INTEGER PRIMARY KEY AUTOINCREMENT, change_id TEXT UNIQUE, node_id TEXT NOT NULL,
        node_type TEXT NOT NULL, parent_id TEXT, country TEXT, effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL, metadata TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_org_node ON org_versions(node_id, effective_from)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_org_parent ON org_versions(parent_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS store_status_events(
        event_id TEXT PRIMARY KEY, store_id TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
        effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_store_status ON store_status_events(store_id, effective_from)")
    conn.execute("""CREATE TABLE IF NOT EXISTS rider_versions(
        id INTEGER PRIMARY KEY AUTOINCREMENT, rider_id TEXT NOT NULL, agent_id TEXT, country TEXT,
        tier TEXT NOT NULL, effective_from TEXT NOT NULL, recorded_at TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_rider ON rider_versions(rider_id, effective_from)")
    conn.execute("""CREATE TABLE IF NOT EXISTS rules(
        rule_id TEXT PRIMARY KEY, country TEXT NOT NULL, settlement_currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL, effective_from TEXT NOT NULL, effective_to TEXT,
        published_at TEXT NOT NULL, tax_mode TEXT NOT NULL, default_tax_rate TEXT NOT NULL,
        category_tax_rates TEXT, settlement_delay_days INTEGER NOT NULL DEFAULT 0,
        commission_tiers TEXT, annual_rebate_tiers TEXT, ext_config TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_rules_country ON rules(country, effective_from)")
    conn.execute("""CREATE TABLE IF NOT EXISTS orders(
        order_id TEXT PRIMARY KEY, country TEXT, store_id TEXT, merchant_id TEXT, agent_id TEXT,
        rider_id TEXT, order_currency TEXT, status TEXT NOT NULL, payload TEXT NOT NULL,
        ordered_at TEXT, recorded_at TEXT, create_event_id TEXT, rule_id TEXT,
        settlement_currency TEXT, decimals INTEGER, fx_rate TEXT, goods_net TEXT,
        splits TEXT, tax_breakdown TEXT, business_time TEXT, period TEXT,
        funds_stage TEXT NOT NULL DEFAULT 'NONE', release_due TEXT, released_at TEXT,
        fault_party TEXT, cancel_stage TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_orders_merchant ON orders(merchant_id, period, status)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_orders_release ON orders(country, funds_stage, release_due)")
    conn.execute("""CREATE TABLE IF NOT EXISTS event_log(
        event_id TEXT PRIMARY KEY, kind TEXT NOT NULL, order_id TEXT, response TEXT, status INTEGER)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS pending_events(
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, kind TEXT NOT NULL,
        event_id TEXT NOT NULL, business_time TEXT, payload TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_pending_order ON pending_events(order_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS ledger_entries(
        seq INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, entry_type TEXT NOT NULL,
        period TEXT, currency TEXT, merchant_id TEXT, agent_id TEXT, rider_id TEXT,
        merchant_delta TEXT, platform_delta TEXT, agent_delta TEXT, rider_delta TEXT,
        tax_delta TEXT, customer_cash_delta TEXT, occurred_at TEXT, recorded_at TEXT,
        explanation TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_ledger_order ON ledger_entries(order_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS postings(
        id INTEGER PRIMARY KEY AUTOINCREMENT, entry_seq INTEGER, order_id TEXT, entity_id TEXT NOT NULL,
        role TEXT, store_id TEXT, currency TEXT NOT NULL, pool TEXT NOT NULL, amount TEXT NOT NULL,
        recorded_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_post_entity ON postings(entity_id, currency)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_post_order ON postings(order_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS release_batches(
        release_id TEXT PRIMARY KEY, response TEXT NOT NULL)""")


def _m2_round2(conn) -> None:
    """第 2 轮：新增表 + 老表加列 + 对第 1 轮存量数据回填（不删表、不丢数据）。"""
    from decimal import Decimal
    import json
    ensure_column(conn, "orders", "facts", "TEXT")
    ensure_column(conn, "orders", "contract_id", "TEXT")
    ensure_column(conn, "orders", "eff_gmv", "TEXT")
    ensure_column(conn, "orders", "plat_comm_net", "TEXT")
    ensure_column(conn, "orders", "agent_comm_net", "TEXT")
    ensure_column(conn, "orders", "refund_state", "TEXT")
    ensure_column(conn, "ledger_entries", "store_id", "TEXT")
    conn.execute("""CREATE TABLE IF NOT EXISTS balances(
        entity_id TEXT NOT NULL, currency TEXT NOT NULL, pool TEXT NOT NULL, amount TEXT NOT NULL,
        PRIMARY KEY(entity_id, currency, pool))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS campaigns(
        campaign_id TEXT PRIMARY KEY, country TEXT, currency TEXT, budget_cap TEXT NOT NULL,
        platform_ratio TEXT, agent_ratio TEXT, merchant_ratio TEXT, min_order_amount TEXT,
        allowed_categories TEXT, effective_from TEXT, effective_to TEXT, recorded_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS campaign_usage(
        id INTEGER PRIMARY KEY AUTOINCREMENT, campaign_id TEXT NOT NULL, order_id TEXT NOT NULL, coupon_id TEXT,
        amount TEXT NOT NULL, recorded_at TEXT, released_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_usage_campaign ON campaign_usage(campaign_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS coupons(
        coupon_id TEXT PRIMARY KEY, campaign_id TEXT, discount_amount TEXT, user_id TEXT, expires_at TEXT,
        status TEXT NOT NULL, order_id TEXT, recorded_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS order_coupons(
        id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL, coupon_id TEXT, campaign_id TEXT,
        bound INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_order_coupons ON order_coupons(order_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS contracts(
        contract_id TEXT PRIMARY KEY, target_id TEXT NOT NULL, target_type TEXT NOT NULL, commission_tiers TEXT,
        settlement_delay_days INTEGER, effective_from TEXT NOT NULL, effective_to TEXT, recorded_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_contract_target ON contracts(target_id, effective_from)")
    conn.execute("""CREATE TABLE IF NOT EXISTS refunds(
        refund_id TEXT PRIMARY KEY, event_id TEXT, order_id TEXT NOT NULL, reason TEXT, status TEXT NOT NULL,
        total_refund TEXT, refunded_at TEXT, recorded_at TEXT, payload TEXT NOT NULL)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_refund_order ON refunds(order_id)")
    conn.execute("""CREATE TABLE IF NOT EXISTS delivery_adjustments(
        adjustment_id TEXT PRIMARY KEY, order_id TEXT NOT NULL, response TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS disputes(
        dispute_id TEXT PRIMARY KEY, order_id TEXT, merchant_id TEXT, currency TEXT, status TEXT NOT NULL,
        verdict TEXT, frozen_amount TEXT, penalty_total TEXT, reason TEXT, opened_at TEXT, recorded_at TEXT,
        resolved_at TEXT, resolve_event_id TEXT, store_id TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS dispute_history(
        id INTEGER PRIMARY KEY AUTOINCREMENT, dispute_id TEXT NOT NULL, status TEXT, frozen_amount TEXT,
        penalty_total TEXT, verdict TEXT, recorded_at TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS vas_charges(
        charge_id TEXT PRIMARY KEY, response TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS clawbacks(
        clawback_id TEXT PRIMARY KEY, response TEXT NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS bracket_settlements(
        settlement_id TEXT PRIMARY KEY, response TEXT NOT NULL)""")
    # ---- 存量回填：第 1 轮老数据补全新增列与余额缓存 ----
    conn.execute("UPDATE ledger_entries SET store_id=(SELECT store_id FROM orders o WHERE o.order_id=ledger_entries.order_id)"
                 " WHERE store_id IS NULL")
    conn.execute("UPDATE orders SET eff_gmv=goods_net WHERE eff_gmv IS NULL AND status='COMPLETED'")
    legacy = conn.execute("SELECT o.order_id, o.payload, o.fx_rate FROM orders o WHERE o.status='COMPLETED' "
                          "AND o.plat_comm_net IS NULL").fetchall()
    for o in legacy:
        e = conn.execute("SELECT platform_delta, agent_delta, rider_delta FROM ledger_entries "
                         "WHERE order_id=? AND entry_type='SETTLEMENT' ORDER BY seq LIMIT 1", (o["order_id"],)).fetchone()
        if e is None:
            continue
        try:
            payload = json.loads(o["payload"])
            fx = Decimal(o["fx_rate"] or "1")
            df = Decimal(str((payload.get("delivery_pricing") or {}).get("customer_delivery_fee", "0"))) * fx
            pc = Decimal(e["platform_delta"]) - (df - Decimal(e["rider_delta"]))
        except Exception:
            pc = Decimal(e["platform_delta"])
        conn.execute("UPDATE orders SET plat_comm_net=?, agent_comm_net=? WHERE order_id=?",
                     (str(pc), e["agent_delta"], o["order_id"]))
    conn.execute("DELETE FROM balances")
    rows = conn.execute("SELECT entity_id, currency, pool, amount FROM postings").fetchall()
    acc: dict = {}
    for r in rows:
        k = (r["entity_id"], r["currency"], r["pool"])
        acc[k] = acc.get(k, Decimal("0")) + Decimal(r["amount"])
    for (ent, ccy, pool), amt in acc.items():
        conn.execute("INSERT INTO balances(entity_id,currency,pool,amount) VALUES (?,?,?,?)", (ent, ccy, pool, str(amt)))

def _m3_round3(conn) -> None:
    """第 3 轮：汇率/过户/提现/银行回单/关账/返点重算相关表；总账补 country 列并回填。"""
    ensure_column(conn, "ledger_entries", "country", "TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_ledger_country_period ON ledger_entries(country, period)")
    conn.execute("""CREATE TABLE IF NOT EXISTS fx_rates(
        base_currency TEXT NOT NULL, quote_currency TEXT NOT NULL, effective_date TEXT NOT NULL,
        rate TEXT NOT NULL, spread_bps INTEGER NOT NULL DEFAULT 0, recorded_at TEXT,
        PRIMARY KEY(base_currency, quote_currency, effective_date, recorded_at))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS store_transfers(
        transfer_id TEXT PRIMARY KEY, store_id TEXT NOT NULL, old_merchant_id TEXT, new_merchant_id TEXT NOT NULL,
        transfer_mode TEXT NOT NULL, effective_from TEXT NOT NULL, recorded_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_transfer_store ON store_transfers(store_id, effective_from)")
    conn.execute("""CREATE TABLE IF NOT EXISTS withdrawals(
        withdrawal_id TEXT PRIMARY KEY, entity_id TEXT NOT NULL, amount TEXT NOT NULL, currency TEXT NOT NULL,
        payout_currency TEXT NOT NULL, payout_amount TEXT NOT NULL, status TEXT NOT NULL, requested_at TEXT,
        recorded_at TEXT, bank_txn_id TEXT, reconciled_at TEXT, returned_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_wd_entity ON withdrawals(entity_id, payout_currency, status)")
    conn.execute("""CREATE TABLE IF NOT EXISTS bank_statements(
        bank_txn_id TEXT PRIMARY KEY, batch_id TEXT, entity_id TEXT, currency TEXT, paid_amount TEXT, bank_fee TEXT,
        paid_at TEXT, withdrawal_ids TEXT, status TEXT NOT NULL, matched_ids TEXT, recorded_at TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_stmt_entity ON bank_statements(entity_id, currency, status)")
    conn.execute("CREATE TABLE IF NOT EXISTS bank_batches(batch_id TEXT PRIMARY KEY, response TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS bank_returns(return_id TEXT PRIMARY KEY, response TEXT NOT NULL)")
    conn.execute("""CREATE TABLE IF NOT EXISTS period_closures(
        country TEXT NOT NULL, period TEXT NOT NULL, closed_at TEXT, entry_count INTEGER, recorded_at TEXT,
        PRIMARY KEY(country, period))""")
    conn.execute("CREATE TABLE IF NOT EXISTS rebate_recalcs(recalc_id TEXT PRIMARY KEY, response TEXT NOT NULL)")
    conn.execute("""UPDATE ledger_entries SET country=(SELECT o.country FROM orders o WHERE o.order_id=ledger_entries.order_id)
        WHERE country IS NULL""")
    conn.execute("""UPDATE ledger_entries SET country=(SELECT v.country FROM org_versions v
        WHERE v.node_id=ledger_entries.merchant_id ORDER BY v.effective_from DESC, v.id DESC LIMIT 1)
        WHERE country IS NULL AND merchant_id IS NOT NULL""")


MIGRATIONS = [
    (1, _m1_round1),
    (2, _m2_round2),
    (3, _m3_round3),
]


def migrate(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version(version INTEGER PRIMARY KEY)")
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    current = row[0] or 0
    for version, fn in MIGRATIONS:
        if version > current:
            fn(conn)
            conn.execute("INSERT OR IGNORE INTO schema_version(version) VALUES (?)", (version,))
