# -*- coding: utf-8 -*-
"""SQLite 仓储层：幂等建表 + 在线增量迁移（严禁删表）+ 各实体 DAO。

所有写操作由 service 层通过 DatabaseManager.transaction() 显式开启事务；
本层 DAO 只接收已打开的连接执行 SQL，保证多步写入的原子性与故障回滚。
"""
from __future__ import annotations

import json
import sqlite3
from decimal import Decimal
from typing import Any, Iterable

from db import DatabaseManager
from money import parse_money

# ---------------------------------------------------------------------------
# Schema（幂等创建；后续轮次只做 ALTER TABLE 增列等在线平滑迁移）
# ---------------------------------------------------------------------------

_DDL_STATEMENTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS org_node_versions (
        version_id INTEGER PRIMARY KEY AUTOINCREMENT,
        node_id TEXT NOT NULL,
        node_type TEXT NOT NULL,
        parent_id TEXT,
        country TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        change_id TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_org_ver_node ON org_node_versions(node_id, version_id)",
    """CREATE TABLE IF NOT EXISTS store_status_events (
        event_id TEXT PRIMARY KEY,
        store_id TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT,
        effective_from TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_store_status ON store_status_events(store_id, effective_from, recorded_at)",
    """CREATE TABLE IF NOT EXISTS riders (
        rider_id TEXT PRIMARY KEY,
        agent_id TEXT NOT NULL,
        country TEXT,
        tier TEXT NOT NULL DEFAULT 'STANDARD',
        effective_from TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS rules (
        rule_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        settlement_currency TEXT NOT NULL,
        currency_decimals INTEGER NOT NULL DEFAULT 2,
        effective_from TEXT NOT NULL,
        effective_to TEXT,
        published_at TEXT NOT NULL,
        tax_mode TEXT NOT NULL DEFAULT 'INCLUSIVE',
        default_tax_rate TEXT NOT NULL DEFAULT '0',
        category_tax_json TEXT NOT NULL DEFAULT '{}',
        settlement_delay_days INTEGER NOT NULL DEFAULT 0,
        commission_tiers_json TEXT NOT NULL DEFAULT '[]',
        annual_rebate_json TEXT NOT NULL DEFAULT '[]',
        ext_config_json TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country, effective_from, published_at)",
    """CREATE TABLE IF NOT EXISTS processed_events (
        event_key TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        response_json TEXT NOT NULL,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS pending_order_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
        action TEXT NOT NULL,
        event_id TEXT NOT NULL UNIQUE,
        payload_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        processed INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pending_order ON pending_order_events(order_id, processed, seq)",
    """CREATE TABLE IF NOT EXISTS orders (
        order_id TEXT PRIMARY KEY,
        channel TEXT,
        country TEXT NOT NULL,
        store_id TEXT NOT NULL,
        rider_id TEXT,
        order_currency TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL,
        ordered_at TEXT NOT NULL,
        recorded_at TEXT,
        completed_at TEXT,
        cancelled_at TEXT,
        settle_at TEXT,
        settle_currency TEXT,
        fx_rate_used TEXT,
        rule_id_used TEXT,
        period TEXT,
        funds_stage TEXT NOT NULL DEFAULT 'NONE',
        release_due TEXT,
        released INTEGER NOT NULL DEFAULT 0,
        goods_charged TEXT,
        goods_net TEXT,
        tax_amount TEXT,
        delivery_fee TEXT,
        merchant_id TEXT,
        agent_id TEXT,
        splits_json TEXT,
        tax_breakdown_json TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant_period ON orders(merchant_id, period, status)",
    "CREATE INDEX IF NOT EXISTS idx_orders_release ON orders(country, funds_stage, released)",
    """CREATE TABLE IF NOT EXISTS ledger_entries (
        entry_seq INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT NOT NULL,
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
        explanation TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id)",
    """CREATE TABLE IF NOT EXISTS accounts (
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        pending_balance TEXT NOT NULL DEFAULT '0',
        settled_balance TEXT NOT NULL DEFAULT '0',
        frozen_balance TEXT NOT NULL DEFAULT '0',
        debt_balance TEXT NOT NULL DEFAULT '0',
        withdrawn_total TEXT NOT NULL DEFAULT '0',
        pending_withdrawal TEXT NOT NULL DEFAULT '0',
        PRIMARY KEY (entity_id, currency)
    )""",
    """CREATE TABLE IF NOT EXISTS releases (
        release_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        release_until TEXT NOT NULL,
        recorded_at TEXT,
        released_orders_count INTEGER NOT NULL DEFAULT 0
    )""",
    # ---------------- Round 2 增量表（幂等创建，绝不删表） ----------------
    """CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id TEXT PRIMARY KEY,
        country TEXT,
        currency TEXT NOT NULL,
        budget_cap TEXT NOT NULL,
        budget_used TEXT NOT NULL DEFAULT '0',
        platform_ratio TEXT NOT NULL DEFAULT '0',
        agent_ratio TEXT NOT NULL DEFAULT '0',
        merchant_ratio TEXT NOT NULL DEFAULT '0',
        min_order_amount TEXT,
        allowed_categories_json TEXT NOT NULL DEFAULT '[]',
        orders_count INTEGER NOT NULL DEFAULT 0,
        effective_from TEXT,
        effective_to TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS coupons (
        coupon_id TEXT PRIMARY KEY,
        campaign_id TEXT,
        discount_amount TEXT NOT NULL,
        user_id TEXT,
        expires_at TEXT,
        status TEXT NOT NULL DEFAULT 'ISSUED',
        platform_ratio TEXT,
        agent_ratio TEXT,
        merchant_ratio TEXT,
        allowed_categories_json TEXT,
        bound_at TEXT,
        used_order_id TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS contracts (
        contract_id TEXT PRIMARY KEY,
        target_id TEXT NOT NULL,
        target_type TEXT NOT NULL,
        commission_tiers_json TEXT NOT NULL DEFAULT '[]',
        settlement_delay_days INTEGER,
        effective_from TEXT,
        effective_to TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id, effective_from)",
    """CREATE TABLE IF NOT EXISTS refunds (
        refund_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        event_id TEXT UNIQUE,
        reason TEXT NOT NULL,
        items_amount TEXT NOT NULL DEFAULT '0',
        delivery_amount TEXT NOT NULL DEFAULT '0',
        tax_amount TEXT NOT NULL DEFAULT '0',
        total_amount TEXT NOT NULL DEFAULT '0',
        status TEXT NOT NULL DEFAULT 'APPLIED',
        refunded_at TEXT NOT NULL,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id)",
    """CREATE TABLE IF NOT EXISTS disputes (
        dispute_id TEXT PRIMARY KEY,
        order_id TEXT,
        merchant_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        freeze_amount TEXT NOT NULL DEFAULT '0',
        status TEXT NOT NULL DEFAULT 'OPEN',
        verdict TEXT,
        penalty_total TEXT,
        opened_at TEXT,
        resolved_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS vas_charges (
        charge_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        country TEXT,
        currency TEXT NOT NULL,
        service_type TEXT,
        amount_ex_tax TEXT NOT NULL,
        tax_amount TEXT NOT NULL DEFAULT '0',
        debt_incurred TEXT NOT NULL DEFAULT '0',
        occurred_at TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS clawbacks (
        clawback_id TEXT PRIMARY KEY,
        merchant_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        recovered_amount TEXT NOT NULL DEFAULT '0',
        remaining_debt TEXT NOT NULL DEFAULT '0',
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS period_adjustments (
        settlement_id TEXT PRIMARY KEY,
        country TEXT,
        period TEXT NOT NULL,
        adjustments_json TEXT NOT NULL DEFAULT '[]',
        settled_at TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS delivery_adjustments (
        adjustment_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        event_id TEXT UNIQUE,
        extra_rider_payout TEXT NOT NULL,
        platform_share TEXT NOT NULL,
        agent_share TEXT NOT NULL,
        reason TEXT,
        occurred_at TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS commission_records (
        rec_id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id TEXT,
        merchant_id TEXT NOT NULL,
        period TEXT NOT NULL,
        currency TEXT NOT NULL,
        platform_commission TEXT NOT NULL,
        agent_commission TEXT NOT NULL,
        kind TEXT NOT NULL,
        occurred_at TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_comm_merchant ON commission_records(merchant_id, period)",
    # ---------------- Round 3 增量表（幂等创建，绝不删表） ----------------
    """CREATE TABLE IF NOT EXISTS fx_rates (
        base_currency TEXT NOT NULL,
        quote_currency TEXT NOT NULL,
        effective_date TEXT NOT NULL,
        rate TEXT NOT NULL,
        spread_bps INTEGER NOT NULL DEFAULT 0,
        recorded_at TEXT,
        PRIMARY KEY (base_currency, quote_currency, effective_date)
    )""",
    """CREATE TABLE IF NOT EXISTS store_transfers (
        transfer_id TEXT PRIMARY KEY,
        store_id TEXT NOT NULL,
        new_merchant_id TEXT NOT NULL,
        new_agent_id TEXT,
        transfer_mode TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id TEXT PRIMARY KEY,
        entity_id TEXT NOT NULL,
        amount TEXT NOT NULL,
        currency TEXT NOT NULL,
        payout_currency TEXT NOT NULL,
        payout_amount TEXT NOT NULL,
        fx_rate_used TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        requested_at TEXT,
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_wd_entity ON withdrawals(entity_id, payout_currency, status)",
    """CREATE TABLE IF NOT EXISTS bank_statements (
        bank_txn_id TEXT PRIMARY KEY,
        batch_id TEXT,
        entity_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        paid_amount TEXT NOT NULL,
        bank_fee TEXT NOT NULL DEFAULT '0',
        paid_at TEXT,
        status TEXT NOT NULL DEFAULT 'UNMATCHED',
        matched_ids_json TEXT NOT NULL DEFAULT '[]',
        recorded_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_bs_entity ON bank_statements(entity_id, currency, status)",
    """CREATE TABLE IF NOT EXISTS bank_returns (
        return_id TEXT PRIMARY KEY,
        withdrawal_id TEXT NOT NULL,
        return_fee TEXT NOT NULL DEFAULT '0',
        reason TEXT,
        returned_at TEXT,
        recorded_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS closed_periods (
        country TEXT NOT NULL,
        period TEXT NOT NULL,
        closed_at TEXT NOT NULL,
        entry_count INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (country, period)
    )""",
    """CREATE TABLE IF NOT EXISTS rebate_recalcs (
        recalc_id TEXT PRIMARY KEY,
        country TEXT NOT NULL,
        year INTEGER NOT NULL,
        resolved_period TEXT NOT NULL,
        adjustments_json TEXT NOT NULL DEFAULT '[]',
        recalculated_at TEXT,
        recorded_at TEXT
    )""",
)

# Round 2 orders 表增量列（在线平滑迁移：PRAGMA 检查后 ALTER TABLE ADD COLUMN）
_ORDERS_NEW_COLUMNS: tuple[tuple[str, str], ...] = (
    ("campaign_consumed_json", "TEXT"),
    ("effective_gmv", "TEXT"),
    ("pooled_amount", "TEXT"),
)


class Repository:
    """面向 service 层的领域仓储（事务边界由调用方掌控）。"""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    # -------------------- schema 管理 --------------------
    def init_schema(self) -> None:
        with self.db.transaction() as conn:
            for ddl in _DDL_STATEMENTS:
                conn.execute(ddl)
            # 在线平滑迁移：老库 orders 表补齐 Round 2 增量列（绝不删表重建）
            cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            for col, ddl in _ORDERS_NEW_COLUMNS:
                if col not in cols:
                    conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
            # 平滑放宽 ledger_entries.order_id 的 NOT NULL 约束（R2 起存在非订单分录：
            # 增值扣费/争议罚没/月度调整）。经典在线重建：建新表→搬数据→改名，数据零丢失。
            info = conn.execute("PRAGMA table_info(ledger_entries)").fetchall()
            col_info = {r[1]: r[3] for r in info}  # name -> notnull
            if col_info.get("order_id"):
                conn.execute("""
                    CREATE TABLE ledger_entries_v2 (
                        entry_seq INTEGER PRIMARY KEY AUTOINCREMENT,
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
                        explanation TEXT
                    )""")
                conn.execute(
                    "INSERT INTO ledger_entries_v2 SELECT * FROM ledger_entries")
                conn.execute("DROP TABLE ledger_entries")
                conn.execute("ALTER TABLE ledger_entries_v2 RENAME TO ledger_entries")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id)")
            # 老库 Round 1 分录反推纯佣金记录（幂等，供月度阶梯重算）
            self.backfill_commission_records(conn)
            # Round 3：ledger 增补 country 列（关账路由与审计按国别），并回填历史分录
            lcols = {r[1] for r in conn.execute("PRAGMA table_info(ledger_entries)").fetchall()}
            if "country" not in lcols:
                conn.execute("ALTER TABLE ledger_entries ADD COLUMN country TEXT")
                conn.execute(
                    "UPDATE ledger_entries SET country = (SELECT o.country FROM orders o"
                    " WHERE o.order_id = ledger_entries.order_id)"
                    " WHERE country IS NULL AND order_id IS NOT NULL")
                conn.execute(
                    "UPDATE ledger_entries SET country = (SELECT v.country FROM vas_charges v"
                    " WHERE v.charge_id = substr(ledger_entries.explanation,"
                    " length('Value-added charge ')+1,"
                    " length(ledger_entries.explanation)-length('Value-added charge ')-1))"
                    " WHERE country IS NULL AND entry_type='VAS_CHARGE'")
            self.backfill_ledger_country(conn)

    def backfill_ledger_country(self, conn) -> None:
        """历史分录 country 兜底回填（幂等：只处理 NULL 行，按关联订单回溯）。"""
        conn.execute(
            "UPDATE ledger_entries SET country = (SELECT o.country FROM orders o"
            " WHERE o.order_id = ledger_entries.order_id)"
            " WHERE country IS NULL AND order_id IS NOT NULL")

    # -------------------- 组织树（双时态版本表） --------------------
    def insert_org_version(self, conn, row: dict) -> None:
        conn.execute(
            "INSERT INTO org_node_versions(node_id,node_type,parent_id,country,effective_from,recorded_at,metadata_json,change_id)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (
                row["node_id"], row["node_type"], row.get("parent_id"), row.get("country"),
                row["effective_from"], row["recorded_at"],
                json.dumps(row.get("metadata") or {}, ensure_ascii=False), row.get("change_id"),
            ),
        )

    @staticmethod
    def _org_version_at(conn, node_id: str, as_of_iso: str | None) -> sqlite3.Row | None:
        if as_of_iso:
            return conn.execute(
                "SELECT * FROM org_node_versions WHERE node_id=? AND effective_from<=? "
                "ORDER BY effective_from DESC, recorded_at DESC, version_id DESC LIMIT 1",
                (node_id, as_of_iso),
            ).fetchone()
        return conn.execute(
            "SELECT * FROM org_node_versions WHERE node_id=? "
            "ORDER BY version_id DESC LIMIT 1",
            (node_id,),
        ).fetchone()

    def get_org_snapshot(self, conn, as_of_iso: str | None = None) -> dict[str, dict]:
        """当前（或 as_of 时点）全量组织节点状态：node_id -> row。"""
        rows = conn.execute("SELECT * FROM org_node_versions ORDER BY version_id").fetchall()
        latest: dict[str, dict] = {}
        for r in rows:
            if as_of_iso is not None and r["effective_from"] > as_of_iso:
                continue
            latest[r["node_id"]] = dict(r)
        return latest

    def ancestors_of(self, snapshot: dict[str, dict], node_id: str) -> list[str]:
        """从 node_id 向上爬到根（含自身），用于权限判定；断链则止于悬空处。"""
        chain: list[str] = []
        seen: set[str] = set()
        cur = node_id
        while cur and cur in snapshot and cur not in seen:
            seen.add(cur)
            chain.append(cur)
            cur = snapshot[cur].get("parent_id")
        return chain

    def can_view(self, snapshot: dict[str, dict], actor: str, target: str) -> bool:
        """上级可看自身与全部下级；同级/下级看上级/跨分支一律 False。"""
        if actor == "HQ":
            return True
        return actor in self.ancestors_of(snapshot, target)

    def subtree(self, snapshot: dict[str, dict], root: str) -> list[str]:
        children_map: dict[str, list[str]] = {}
        for nid, row in snapshot.items():
            children_map.setdefault(row.get("parent_id"), []).append(nid)
        out: list[str] = []
        stack = [root]
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(children_map.get(cur, []))
        return out

    # -------------------- 门店状态 --------------------
    def insert_store_status(self, conn, event_id: str, store_id: str, status: str,
                            reason: str | None, effective_from: str, recorded_at: str) -> None:
        conn.execute(
            "INSERT INTO store_status_events(event_id,store_id,status,reason,effective_from,recorded_at)"
            " VALUES(?,?,?,?,?,?)",
            (event_id, store_id, status, reason, effective_from, recorded_at),
        )

    def store_status_at(self, conn, store_id: str, at_iso: str | None) -> str:
        """at_iso 时点生效的门店状态（无记录默认 ACTIVE）。"""
        if at_iso:
            row = conn.execute(
                "SELECT status FROM store_status_events WHERE store_id=? AND effective_from<=?"
                " ORDER BY effective_from DESC, recorded_at DESC, rowid DESC LIMIT 1",
                (store_id, at_iso),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT status FROM store_status_events WHERE store_id=?"
                " ORDER BY effective_from DESC, recorded_at DESC, rowid DESC LIMIT 1",
                (store_id,),
            ).fetchone()
        return row["status"] if row else "ACTIVE"

    def store_status_effective_from(self, conn, store_id: str, at_iso: str | None) -> str | None:
        """at_iso 时点生效状态的 effective_from（无记录返回 None）。"""
        if at_iso:
            row = conn.execute(
                "SELECT effective_from FROM store_status_events WHERE store_id=? AND effective_from<=?"
                " ORDER BY effective_from DESC, recorded_at DESC, rowid DESC LIMIT 1",
                (store_id, at_iso),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT effective_from FROM store_status_events WHERE store_id=?"
                " ORDER BY effective_from DESC, recorded_at DESC, rowid DESC LIMIT 1",
                (store_id,),
            ).fetchone()
        return row["effective_from"] if row else None

    def store_status_event_exists(self, conn, event_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM store_status_events WHERE event_id=?", (event_id,)
        ).fetchone() is not None

    # -------------------- 骑手 --------------------
    def upsert_rider(self, conn, rider_id: str, agent_id: str, country: str | None,
                     tier: str, effective_from: str | None, recorded_at: str | None) -> None:
        conn.execute(
            "INSERT INTO riders(rider_id,agent_id,country,tier,effective_from,recorded_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(rider_id) DO UPDATE SET agent_id=excluded.agent_id,"
            " country=excluded.country, tier=excluded.tier,"
            " effective_from=excluded.effective_from, recorded_at=excluded.recorded_at",
            (rider_id, agent_id, country, tier, effective_from, recorded_at),
        )

    def get_rider(self, conn, rider_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM riders WHERE rider_id=?", (rider_id,)).fetchone()

    # -------------------- 国家规则 --------------------
    def upsert_rule(self, conn, r: dict) -> None:
        conn.execute(
            "INSERT INTO rules(rule_id,country,settlement_currency,currency_decimals,effective_from,"
            " effective_to,published_at,tax_mode,default_tax_rate,category_tax_json,"
            " settlement_delay_days,commission_tiers_json,annual_rebate_json,ext_config_json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(rule_id) DO UPDATE SET country=excluded.country,"
            " settlement_currency=excluded.settlement_currency,"
            " currency_decimals=excluded.currency_decimals,"
            " effective_from=excluded.effective_from, effective_to=excluded.effective_to,"
            " published_at=excluded.published_at, tax_mode=excluded.tax_mode,"
            " default_tax_rate=excluded.default_tax_rate,"
            " category_tax_json=excluded.category_tax_json,"
            " settlement_delay_days=excluded.settlement_delay_days,"
            " commission_tiers_json=excluded.commission_tiers_json,"
            " annual_rebate_json=excluded.annual_rebate_json,"
            " ext_config_json=excluded.ext_config_json",
            (
                r["rule_id"], r["country"], r["settlement_currency"], r["currency_decimals"],
                r["effective_from"], r.get("effective_to"), r.get("published_at") or r["effective_from"],
                r["tax_mode"], r["default_tax_rate"], json.dumps(r["category_tax_rates"], ensure_ascii=False),
                r["settlement_delay_days"], json.dumps(r["commission_tiers"], ensure_ascii=False),
                json.dumps(r.get("annual_rebate_tiers") or [], ensure_ascii=False),
                json.dumps(r.get("ext_config") or {}, ensure_ascii=False),
            ),
        )

    def active_rule(self, conn, country: str, at_iso: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM rules WHERE country=? AND effective_from<=?"
            " AND (effective_to IS NULL OR effective_to>?)"
            " ORDER BY effective_from DESC, published_at DESC, rule_id DESC LIMIT 1",
            (country, at_iso, at_iso),
        ).fetchone()

    @staticmethod
    def rule_from_row(row: sqlite3.Row) -> dict:
        return {
            "rule_id": row["rule_id"],
            "country": row["country"],
            "settlement_currency": row["settlement_currency"],
            "currency_decimals": int(row["currency_decimals"]),
            "effective_from": row["effective_from"],
            "effective_to": row["effective_to"],
            "published_at": row["published_at"],
            "tax_mode": row["tax_mode"],
            "default_tax_rate": row["default_tax_rate"],
            "category_tax_rates": json.loads(row["category_tax_json"]),
            "settlement_delay_days": int(row["settlement_delay_days"]),
            "commission_tiers": json.loads(row["commission_tiers_json"]),
            "annual_rebate_tiers": json.loads(row["annual_rebate_json"]),
            "ext_config": json.loads(row["ext_config_json"]),
        }

    # -------------------- 幂等事件 --------------------
    def get_processed_event(self, conn, event_key: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM processed_events WHERE event_key=?", (event_key,)
        ).fetchone()

    def record_event(self, conn, event_key: str, scope: str, response: dict, recorded_at: str) -> None:
        conn.execute(
            "INSERT INTO processed_events(event_key,scope,response_json,recorded_at) VALUES(?,?,?,?)",
            (event_key, scope, json.dumps(response, ensure_ascii=False), recorded_at),
        )

    def update_event_response(self, conn, event_key: str, response: dict) -> None:
        conn.execute(
            "UPDATE processed_events SET response_json=? WHERE event_key=?",
            (json.dumps(response, ensure_ascii=False), event_key),
        )

    # -------------------- 乱序暂存 --------------------
    def stage_order_event(self, conn, order_id: str, action: str, event_id: str,
                          payload: dict, recorded_at: str) -> None:
        conn.execute(
            "INSERT INTO pending_order_events(order_id,action,event_id,payload_json,recorded_at)"
            " VALUES(?,?,?,?,?)",
            (order_id, action, event_id, json.dumps(payload, ensure_ascii=False), recorded_at),
        )

    def pop_pending_events(self, conn, order_id: str) -> list[sqlite3.Row]:
        rows = conn.execute(
            "SELECT * FROM pending_order_events WHERE order_id=? AND processed=0 ORDER BY seq",
            (order_id,),
        ).fetchall()
        return rows

    def mark_pending_processed(self, conn, seq: int) -> None:
        conn.execute("UPDATE pending_order_events SET processed=1 WHERE seq=?", (seq,))

    # -------------------- 订单 --------------------
    def get_order(self, conn, order_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM orders WHERE order_id=?", (order_id,)).fetchone()

    def insert_order(self, conn, o: dict) -> None:
        conn.execute(
            "INSERT INTO orders(order_id,channel,country,store_id,rider_id,order_currency,payload_json,"
            " status,ordered_at,recorded_at,completed_at,cancelled_at,settle_at,settle_currency,"
            " fx_rate_used,rule_id_used,period,funds_stage,release_due,released,"
            " goods_charged,goods_net,tax_amount,delivery_fee,merchant_id,agent_id,"
            " splits_json,tax_breakdown_json,campaign_consumed_json,effective_gmv)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                o["order_id"], o.get("channel"), o["country"], o["store_id"], o.get("rider_id"),
                o["order_currency"], o["payload_json"], o["status"], o["ordered_at"],
                o.get("recorded_at"), o.get("completed_at"), o.get("cancelled_at"), o.get("settle_at"),
                o.get("settle_currency"), o.get("fx_rate_used"), o.get("rule_id_used"), o.get("period"),
                o.get("funds_stage", "NONE"), o.get("release_due"), 0,
                o.get("goods_charged"), o.get("goods_net"), o.get("tax_amount"), o.get("delivery_fee"),
                o.get("merchant_id"), o.get("agent_id"), o.get("splits_json"), o.get("tax_breakdown_json"),
                o.get("campaign_consumed_json"), o.get("effective_gmv"),
            ),
        )

    def update_order_settlement(self, conn, order_id: str, fields: dict) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(
            f"UPDATE orders SET {sets} WHERE order_id=?",
            (*fields.values(), order_id),
        )

    def prior_month_net_gmv(self, conn, merchant_id: str, period: str, before_iso: str) -> str:
        """该商家当月、在本单之前已完成订单的累计不含税商品净额（Decimal 精确累加，绝不 SUM 浮点）。"""
        rows = conn.execute(
            "SELECT goods_net FROM orders"
            " WHERE merchant_id=? AND period=? AND status='COMPLETED' AND completed_at<?",
            (merchant_id, period, before_iso),
        ).fetchall()
        total = Decimal("0")
        for r in rows:
            total += parse_money(r["goods_net"] or "0")
        return str(total)

    # -------------------- 账本与账户 --------------------
    def insert_ledger_entry(self, conn, e: dict) -> int:
        cur = conn.execute(
            "INSERT INTO ledger_entries(order_id,entry_type,period,currency,country,merchant_id,agent_id,rider_id,"
            " merchant_delta,platform_delta,agent_delta,rider_delta,tax_delta,customer_cash_delta,"
            " occurred_at,recorded_at,explanation)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                e["order_id"], e["entry_type"], e["period"], e["currency"], e.get("country"),
                e.get("merchant_id"), e.get("agent_id"), e.get("rider_id"), e["merchant_delta"],
                e["platform_delta"], e["agent_delta"], e["rider_delta"], e["tax_delta"],
                e["customer_cash_delta"], e["occurred_at"], e["recorded_at"], e.get("explanation"),
            ),
        )
        return int(cur.lastrowid or 0)

    def ledger_for_order(self, conn, order_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM ledger_entries WHERE order_id=? ORDER BY entry_seq", (order_id,)
        ).fetchall()

    def _bump_account_field(self, conn, entity_id: str, currency: str, field: str, delta: str,
                            sign: int = 1) -> None:
        """账户字段精确增量（Python Decimal 算术，SQLite 仅存定点字符串）。"""
        if not delta or delta == "0":
            return
        row = conn.execute(
            f"SELECT {field} AS v FROM accounts WHERE entity_id=? AND currency=?",
            (entity_id, currency),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO accounts(entity_id,currency) VALUES(?,?)", (entity_id, currency)
            )
            old = Decimal("0")
        else:
            old = parse_money(row["v"] or "0")
        new = old + sign * parse_money(delta)
        conn.execute(
            f"UPDATE accounts SET {field}=? WHERE entity_id=? AND currency=?",
            (str(new), entity_id, currency),
        )

    def credit_pending(self, conn, entity_id: str, currency: str, delta_positive: str) -> None:
        self._bump_account_field(conn, entity_id, currency, "pending_balance", delta_positive, +1)

    def debit_debt(self, conn, entity_id: str, currency: str, delta_abs: str) -> None:
        self._bump_account_field(conn, entity_id, currency, "debt_balance", delta_abs, +1)

    def move_pending_to_settled(self, conn, entity_id: str, currency: str, amount: str) -> None:
        """结转（带防御：账户池余额封顶，绝不扣负——资金已被扣用的订单由订单粒度路径处理）。"""
        row = self.get_account(conn, entity_id, currency)
        avail = parse_money(row["pending_balance"] or "0") if row else Decimal("0")
        take = min(avail, parse_money(amount))
        if take <= 0:
            return
        self._bump_account_field(conn, entity_id, currency, "pending_balance", str(take), -1)
        self._bump_account_field(conn, entity_id, currency, "settled_balance", str(take), +1)

    def get_account(self, conn, entity_id: str, currency: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM accounts WHERE entity_id=? AND currency=?", (entity_id, currency)
        ).fetchone()

    # -------------------- 担保释放 --------------------
    def release_candidates(self, conn, country: str, release_until_iso: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM orders WHERE country=? AND funds_stage='PENDING' AND released=0"
            " AND release_due IS NOT NULL AND release_due<=?",
            (country, release_until_iso),
        ).fetchall()

    def record_release(self, conn, release_id: str, country: str, release_until: str,
                       recorded_at: str, count: int) -> None:
        conn.execute(
            "INSERT INTO releases(release_id,country,release_until,recorded_at,released_orders_count)"
            " VALUES(?,?,?,?,?)",
            (release_id, country, release_until, recorded_at, count),
        )

    def get_release(self, conn, release_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM releases WHERE release_id=?", (release_id,)).fetchone()

    # =====================================================================
    # Round 2 增量 DAO
    # =====================================================================
    # -------------------- 营销活动与券 --------------------
    def upsert_campaign(self, conn, c: dict) -> None:
        conn.execute(
            "INSERT INTO campaigns(campaign_id,country,currency,budget_cap,budget_used,platform_ratio,"
            " agent_ratio,merchant_ratio,min_order_amount,allowed_categories_json,orders_count,"
            " effective_from,effective_to,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,?)"
            " ON CONFLICT(campaign_id) DO UPDATE SET country=excluded.country,"
            " currency=excluded.currency, budget_cap=excluded.budget_cap,"
            " platform_ratio=excluded.platform_ratio, agent_ratio=excluded.agent_ratio,"
            " merchant_ratio=excluded.merchant_ratio, min_order_amount=excluded.min_order_amount,"
            " allowed_categories_json=excluded.allowed_categories_json,"
            " effective_from=excluded.effective_from, effective_to=excluded.effective_to,"
            " recorded_at=excluded.recorded_at",
            (
                c["campaign_id"], c.get("country"), c["currency"], c["budget_cap"],
                c.get("budget_used", "0"), c["platform_ratio"], c["agent_ratio"], c["merchant_ratio"],
                c.get("min_order_amount"), json.dumps(c.get("allowed_categories") or []),
                c.get("effective_from"), c.get("effective_to"), c.get("recorded_at"),
            ),
        )

    def get_campaign(self, conn, campaign_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM campaigns WHERE campaign_id=?", (campaign_id,)).fetchone()

    def consume_campaign_budget(self, conn, campaign_id: str, amount: str, sign: int = 1,
                                orders_delta: int = 1) -> None:
        """预算精确增减（Python Decimal，SQLite 仅存字符串）。"""
        row = self.get_campaign(conn, campaign_id)
        used = parse_money(row["budget_used"] or "0") if row else Decimal("0")
        cnt = int(row["orders_count"] or 0) if row else 0
        new_used = used + sign * parse_money(amount)
        conn.execute(
            "UPDATE campaigns SET budget_used=?, orders_count=? WHERE campaign_id=?",
            (str(new_used), max(0, cnt + orders_delta), campaign_id),
        )

    def upsert_coupon(self, conn, c: dict) -> None:
        conn.execute(
            "INSERT INTO coupons(coupon_id,campaign_id,discount_amount,user_id,expires_at,status,"
            " platform_ratio,agent_ratio,merchant_ratio,allowed_categories_json,bound_at,used_order_id)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(coupon_id) DO UPDATE SET campaign_id=excluded.campaign_id,"
            " discount_amount=excluded.discount_amount, user_id=excluded.user_id,"
            " expires_at=excluded.expires_at, status=excluded.status,"
            " platform_ratio=excluded.platform_ratio, agent_ratio=excluded.agent_ratio,"
            " merchant_ratio=excluded.merchant_ratio,"
            " allowed_categories_json=excluded.allowed_categories_json,"
            " bound_at=excluded.bound_at",
            (
                c["coupon_id"], c.get("campaign_id"), c["discount_amount"], c.get("user_id"),
                c.get("expires_at"), c.get("status", "ISSUED"), c.get("platform_ratio"),
                c.get("agent_ratio"), c.get("merchant_ratio"),
                json.dumps(c["allowed_categories"]) if c.get("allowed_categories") is not None else None,
                c.get("bound_at"), c.get("used_order_id"),
            ),
        )

    def get_coupon(self, conn, coupon_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM coupons WHERE coupon_id=?", (coupon_id,)).fetchone()

    def set_coupon_status(self, conn, coupon_id: str, status: str, used_order_id: str | None = None) -> None:
        conn.execute(
            "UPDATE coupons SET status=?, used_order_id=? WHERE coupon_id=?",
            (status, used_order_id, coupon_id),
        )

    # -------------------- 商家/门店专属协议 --------------------
    def upsert_contract(self, conn, c: dict) -> None:
        conn.execute(
            "INSERT INTO contracts(contract_id,target_id,target_type,commission_tiers_json,"
            " settlement_delay_days,effective_from,effective_to,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?)"
            " ON CONFLICT(contract_id) DO UPDATE SET target_id=excluded.target_id,"
            " target_type=excluded.target_type, commission_tiers_json=excluded.commission_tiers_json,"
            " settlement_delay_days=excluded.settlement_delay_days,"
            " effective_from=excluded.effective_from, effective_to=excluded.effective_to,"
            " recorded_at=excluded.recorded_at",
            (
                c["contract_id"], c["target_id"], c["target_type"],
                json.dumps(c.get("commission_tiers") or []),
                c.get("settlement_delay_days"), c.get("effective_from"), c.get("effective_to"),
                c.get("recorded_at"),
            ),
        )

    def active_contract(self, conn, target_id: str, at_iso: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM contracts WHERE target_id=? AND effective_from<=?"
            " AND (effective_to IS NULL OR effective_to>?)"
            " ORDER BY effective_from DESC, recorded_at DESC LIMIT 1",
            (target_id, at_iso, at_iso),
        ).fetchone()

    # -------------------- 售后退款 --------------------
    def insert_refund(self, conn, r: dict) -> None:
        conn.execute(
            "INSERT INTO refunds(refund_id,order_id,event_id,reason,items_amount,delivery_amount,"
            " tax_amount,total_amount,status,refunded_at,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["refund_id"], r["order_id"], r.get("event_id"), r["reason"],
                r["items_amount"], r["delivery_amount"], r["tax_amount"], r["total_amount"],
                r.get("status", "APPLIED"), r["refunded_at"], r["recorded_at"],
            ),
        )

    def get_refund(self, conn, refund_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM refunds WHERE refund_id=?", (refund_id,)).fetchone()

    def refunds_for_order(self, conn, order_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM refunds WHERE order_id=? ORDER BY refunded_at, rowid", (order_id,)
        ).fetchall()

    # -------------------- 争议仲裁 --------------------
    def insert_dispute(self, conn, d: dict) -> None:
        conn.execute(
            "INSERT INTO disputes(dispute_id,order_id,merchant_id,currency,freeze_amount,status,"
            " verdict,penalty_total,opened_at,resolved_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                d["dispute_id"], d.get("order_id"), d["merchant_id"], d["currency"],
                d["freeze_amount"], d.get("status", "OPEN"), d.get("verdict"),
                d.get("penalty_total"), d.get("opened_at"), d.get("resolved_at"),
            ),
        )

    def get_dispute(self, conn, dispute_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM disputes WHERE dispute_id=?", (dispute_id,)).fetchone()

    def update_dispute(self, conn, dispute_id: str, fields: dict) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE disputes SET {sets} WHERE dispute_id=?", (*fields.values(), dispute_id))

    # -------------------- 增值扣费 / 追偿 / 月度清算 / 骑手调整 --------------------
    def insert_vas_charge(self, conn, v: dict) -> None:
        conn.execute(
            "INSERT INTO vas_charges(charge_id,merchant_id,country,currency,service_type,"
            " amount_ex_tax,tax_amount,debt_incurred,occurred_at,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                v["charge_id"], v["merchant_id"], v.get("country"), v["currency"],
                v.get("service_type"), v["amount_ex_tax"], v["tax_amount"],
                v.get("debt_incurred", "0"), v.get("occurred_at"), v.get("recorded_at"),
            ),
        )

    def get_vas_charge(self, conn, charge_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM vas_charges WHERE charge_id=?", (charge_id,)).fetchone()

    def insert_clawback(self, conn, c: dict) -> None:
        conn.execute(
            "INSERT INTO clawbacks(clawback_id,merchant_id,currency,recovered_amount,remaining_debt,recorded_at)"
            " VALUES(?,?,?,?,?,?)",
            (c["clawback_id"], c["merchant_id"], c["currency"], c["recovered_amount"],
             c["remaining_debt"], c["recorded_at"]),
        )

    def get_clawback(self, conn, clawback_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM clawbacks WHERE clawback_id=?", (clawback_id,)).fetchone()

    def insert_period_adjustment(self, conn, p: dict) -> None:
        conn.execute(
            "INSERT INTO period_adjustments(settlement_id,country,period,adjustments_json,settled_at,recorded_at)"
            " VALUES(?,?,?,?,?,?)",
            (p["settlement_id"], p.get("country"), p["period"],
             json.dumps(p["adjustments"]), p.get("settled_at"), p.get("recorded_at")),
        )

    def get_period_adjustment(self, conn, settlement_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM period_adjustments WHERE settlement_id=?", (settlement_id,)
        ).fetchone()

    def insert_delivery_adjustment(self, conn, a: dict) -> None:
        conn.execute(
            "INSERT INTO delivery_adjustments(adjustment_id,order_id,event_id,extra_rider_payout,"
            " platform_share,agent_share,reason,occurred_at,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                a["adjustment_id"], a["order_id"], a.get("event_id"), a["extra_rider_payout"],
                a["platform_share"], a["agent_share"], a.get("reason"),
                a.get("occurred_at"), a.get("recorded_at"),
            ),
        )

    def get_delivery_adjustment(self, conn, adjustment_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM delivery_adjustments WHERE adjustment_id=?", (adjustment_id,)
        ).fetchone()

    def delivery_adjustments_for_order(self, conn, order_id: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM delivery_adjustments WHERE order_id=?", (order_id,)
        ).fetchall()

    # -------------------- 账户冻结 / 穿仓扣款 / 追偿 --------------------
    def adjust_frozen(self, conn, entity_id: str, currency: str, delta: str) -> None:
        self._bump_account_field(conn, entity_id, currency, "frozen_balance", delta, +1)

    def debit_entity_balance(self, conn, entity_id: str, currency: str, amount: str) -> str:
        """从实体账户扣款：先冲待结算池，再扣可用已结余（不含冻结），扣穿缺口转入穿仓欠款。

        返回本次实际新产生的穿仓欠款金额字符串。
        """
        rest = parse_money(amount)
        if rest <= 0:
            return "0"
        row = self.get_account(conn, entity_id, currency)
        pending = parse_money(row["pending_balance"] or "0") if row else Decimal("0")
        settled = parse_money(row["settled_balance"] or "0") if row else Decimal("0")
        frozen = parse_money(row["frozen_balance"] or "0") if row else Decimal("0")
        take_pending = min(pending, rest)
        if take_pending > 0:
            self._bump_account_field(conn, entity_id, currency, "pending_balance", str(take_pending), -1)
            rest -= take_pending
        if rest > 0:
            available_settled = max(Decimal("0"), settled - frozen)
            take_settled = min(available_settled, rest)
            if take_settled > 0:
                self._bump_account_field(conn, entity_id, currency, "settled_balance", str(take_settled), -1)
                rest -= take_settled
        if rest > 0:
            self._bump_account_field(conn, entity_id, currency, "debt_balance", str(rest), +1)
            return str(rest)
        return "0"

    def debit_merchant_with_pool(self, conn, merchant_id: str, currency: str, amount: str) -> str:
        """商家扣款（订单粒度感知版）：按 settle_at 升序冲减名下在途订单的池内余额，
        池被扣穿的订单同步标记 RELEASED，保证账户池与订单资金状态永远一致、绝不扣负。
        返回本次实际新产生的穿仓欠款金额字符串。
        """
        rest = parse_money(amount)
        if rest <= 0:
            return "0"
        rows = conn.execute(
            "SELECT order_id, pooled_amount FROM orders WHERE merchant_id=? AND settle_currency=?"
            " AND funds_stage='PENDING' AND released=0 ORDER BY settle_at, order_id",
            (merchant_id, currency),
        ).fetchall()
        pending_taken = Decimal("0")
        for r in rows:
            if rest <= 0:
                break
            pooled = parse_money(r["pooled_amount"] or "0")
            if pooled <= 0:
                # 池内已无该单资金（此前被扣用）→ 直接补标记结清
                conn.execute(
                    "UPDATE orders SET funds_stage='RELEASED', released=1 WHERE order_id=?",
                    (r["order_id"],))
                continue
            take = min(pooled, rest)
            new_pooled = pooled - take
            conn.execute(
                "UPDATE orders SET pooled_amount=? WHERE order_id=?",
                (str(new_pooled), r["order_id"]))
            if new_pooled <= 0:
                conn.execute(
                    "UPDATE orders SET funds_stage='RELEASED', released=1 WHERE order_id=?",
                    (r["order_id"],))
            pending_taken += take
            rest -= take
        if pending_taken > 0:
            self._bump_account_field(conn, merchant_id, currency, "pending_balance",
                                     str(pending_taken), -1)
        # 剩余部分走 settled → debt
        if rest > 0:
            return self.debit_entity_balance(conn, merchant_id, currency, str(rest))
        return "0"

    def clawback_settle(self, conn, merchant_id: str, currency: str, amount: str) -> None:
        """用可用已结余冲抵穿仓欠款：debt 减、settled 减，返回实际冲抵额。"""
        debt = parse_money(self._field(conn, merchant_id, currency, "debt_balance"))
        recover = min(debt, parse_money(amount))
        if recover <= 0:
            return
        self._bump_account_field(conn, merchant_id, currency, "debt_balance", str(recover), -1)
        self._bump_account_field(conn, merchant_id, currency, "settled_balance", str(recover), -1)

    def _field(self, conn, entity_id: str, currency: str, field: str) -> str:
        row = self.get_account(conn, entity_id, currency)
        return (row[field] if row is not None else None) or "0"

    # -------------------- 纯佣金记录（月度阶梯重算依据） --------------------
    def insert_commission_record(self, conn, r: dict) -> None:
        conn.execute(
            "INSERT INTO commission_records(order_id,merchant_id,period,currency,"
            " platform_commission,agent_commission,kind,occurred_at,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (
                r.get("order_id"), r["merchant_id"], r["period"], r["currency"],
                r["platform_commission"], r["agent_commission"], r["kind"],
                r.get("occurred_at"), r.get("recorded_at"),
            ),
        )

    def commission_sums(self, conn, merchant_id: str, period: str) -> tuple[Decimal, Decimal]:
        """该商家该月累计已收纯佣金（含退款回冲负项与月度调整项），Decimal 精确累加。"""
        rows = conn.execute(
            "SELECT platform_commission, agent_commission FROM commission_records"
            " WHERE merchant_id=? AND period=?",
            (merchant_id, period),
        ).fetchall()
        pc = Decimal("0")
        ac = Decimal("0")
        for r in rows:
            pc += parse_money(r["platform_commission"] or "0")
            ac += parse_money(r["agent_commission"] or "0")
        return pc, ac

    def backfill_commission_records(self, conn) -> None:
        """一次性把 Round 1 时期的账本分录反推为纯佣金记录（幂等：只补缺失）。

        反推公式：pc = platform_delta - delivery_fee + rider_delta（对 R1 无券单精确成立）；
        R2 起含券订单由结算路径直接写入，不走回填。
        """
        rows = conn.execute(
            "SELECT l.order_id, l.entry_type, l.merchant_id, l.period, l.currency,"
            " l.platform_delta, l.agent_delta, l.rider_delta, o.delivery_fee AS o_delivery_fee,"
            " o.campaign_consumed_json AS o_ccj"
            " FROM ledger_entries l"
            " JOIN orders o ON o.order_id=l.order_id"
            " WHERE l.entry_type IN ('SETTLEMENT','CANCEL_SETTLEMENT')"
            " AND (o.campaign_consumed_json IS NULL)"
        ).fetchall()
        for r in rows:
            exists = conn.execute(
                "SELECT 1 FROM commission_records WHERE order_id=?"
                " AND kind IN ('SETTLE','CANCEL_SETTLE','BACKFILL')",
                (r["order_id"],),
            ).fetchone()
            if exists is not None:
                continue
            pc = (parse_money(r["platform_delta"] or "0")
                  - parse_money(r["o_delivery_fee"] or "0")
                  + parse_money(r["rider_delta"] or "0"))
            self.insert_commission_record(conn, {
                "order_id": r["order_id"], "merchant_id": r["merchant_id"],
                "period": r["period"], "currency": r["currency"],
                "platform_commission": str(pc), "agent_commission": r["agent_delta"],
                "kind": "BACKFILL", "occurred_at": None, "recorded_at": None,
            })

    def month_completed_orders(self, conn, merchant_id: str, period: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM orders WHERE merchant_id=? AND period=? AND status='COMPLETED'",
            (merchant_id, period),
        ).fetchall()

    def period_merchant_ids(self, conn, country: str, period: str) -> list[str]:
        rows = conn.execute(
            "SELECT DISTINCT merchant_id FROM orders WHERE country=? AND period=?"
            " AND merchant_id IS NOT NULL",
            (country, period),
        ).fetchall()
        return [r["merchant_id"] for r in rows]

    def pending_for_merchant(self, conn, merchant_id: str,
                             currency: str | None = None) -> list[sqlite3.Row]:
        if currency:
            return conn.execute(
                "SELECT * FROM orders WHERE merchant_id=? AND funds_stage='PENDING' AND settle_currency=?",
                (merchant_id, currency),
            ).fetchall()
        return conn.execute(
            "SELECT * FROM orders WHERE merchant_id=? AND funds_stage='PENDING'",
            (merchant_id,),
        ).fetchall()

    # =====================================================================
    # Round 3 增量 DAO
    # =====================================================================
    # -------------------- 汇率牌价 --------------------
    def upsert_fx_rate(self, conn, r: dict) -> None:
        conn.execute(
            "INSERT INTO fx_rates(base_currency,quote_currency,effective_date,rate,spread_bps,recorded_at)"
            " VALUES(?,?,?,?,?,?)"
            " ON CONFLICT(base_currency,quote_currency,effective_date) DO UPDATE SET"
            " rate=excluded.rate, spread_bps=excluded.spread_bps, recorded_at=excluded.recorded_at",
            (r["base_currency"], r["quote_currency"], r["effective_date"], r["rate"],
             int(r.get("spread_bps") or 0), r.get("recorded_at")),
        )

    def latest_fx_rate(self, conn, base: str, quote: str, date_iso: str,
                       recorded_before: str | None = None) -> sqlite3.Row | None:
        if recorded_before:
            return conn.execute(
                "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=?"
                " AND effective_date<=? AND (recorded_at IS NULL OR recorded_at<=?)"
                " ORDER BY effective_date DESC, recorded_at DESC LIMIT 1",
                (base, quote, date_iso, recorded_before),
            ).fetchone()
        return conn.execute(
            "SELECT * FROM fx_rates WHERE base_currency=? AND quote_currency=?"
            " AND effective_date<=? ORDER BY effective_date DESC, recorded_at DESC LIMIT 1",
            (base, quote, date_iso),
        ).fetchone()

    # -------------------- 门店过户 --------------------
    def insert_transfer(self, conn, t: dict) -> None:
        conn.execute(
            "INSERT INTO store_transfers(transfer_id,store_id,new_merchant_id,new_agent_id,"
            " transfer_mode,effective_from,recorded_at) VALUES(?,?,?,?,?,?,?)",
            (t["transfer_id"], t["store_id"], t["new_merchant_id"], t.get("new_agent_id"),
             t["transfer_mode"], t["effective_from"], t.get("recorded_at")),
        )

    def get_transfer(self, conn, transfer_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM store_transfers WHERE transfer_id=?",
                            (transfer_id,)).fetchone()

    def assume_transfer_at(self, conn, store_id: str, event_at_iso: str) -> sqlite3.Row | None:
        """该门店在事件时点已生效的最近一次承债式过户（无则 None）。"""
        return conn.execute(
            "SELECT * FROM store_transfers WHERE store_id=? AND transfer_mode='ASSUME_LIABILITIES'"
            " AND effective_from<=? ORDER BY effective_from DESC LIMIT 1",
            (store_id, event_at_iso),
        ).fetchone()

    # -------------------- 提现 --------------------
    def insert_withdrawal(self, conn, w: dict) -> None:
        conn.execute(
            "INSERT INTO withdrawals(withdrawal_id,entity_id,amount,currency,payout_currency,"
            " payout_amount,fx_rate_used,status,requested_at,recorded_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (w["withdrawal_id"], w["entity_id"], w["amount"], w["currency"],
             w["payout_currency"], w["payout_amount"], w.get("fx_rate_used"),
             w.get("status", "PENDING"), w.get("requested_at"), w.get("recorded_at")),
        )

    def get_withdrawal(self, conn, withdrawal_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM withdrawals WHERE withdrawal_id=?",
                            (withdrawal_id,)).fetchone()

    def pending_withdrawals(self, conn, entity_id: str, payout_currency: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM withdrawals WHERE entity_id=? AND payout_currency=? AND status='PENDING'"
            " ORDER BY requested_at, withdrawal_id",
            (entity_id, payout_currency),
        ).fetchall()

    def update_withdrawal(self, conn, withdrawal_id: str, fields: dict) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE withdrawals SET {sets} WHERE withdrawal_id=?",
                     (*fields.values(), withdrawal_id))

    # -------------------- 银行水单 / 退汇 --------------------
    def insert_bank_statement(self, conn, s: dict) -> None:
        conn.execute(
            "INSERT INTO bank_statements(bank_txn_id,batch_id,entity_id,currency,paid_amount,"
            " bank_fee,paid_at,status,matched_ids_json,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (s["bank_txn_id"], s.get("batch_id"), s["entity_id"], s["currency"],
             s["paid_amount"], s.get("bank_fee", "0"), s.get("paid_at"), s.get("status", "UNMATCHED"),
             json.dumps(s.get("matched_ids") or []), s.get("recorded_at")),
        )

    def get_bank_statement(self, conn, bank_txn_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM bank_statements WHERE bank_txn_id=?",
                            (bank_txn_id,)).fetchone()

    def unmatched_statements(self, conn, entity_id: str, currency: str) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM bank_statements WHERE entity_id=? AND currency=? AND status='UNMATCHED'"
            " ORDER BY recorded_at, rowid",
            (entity_id, currency),
        ).fetchall()

    def update_bank_statement(self, conn, bank_txn_id: str, fields: dict) -> None:
        sets = ", ".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE bank_statements SET {sets} WHERE bank_txn_id=?",
                     (*fields.values(), bank_txn_id))

    def insert_bank_return(self, conn, r: dict) -> None:
        conn.execute(
            "INSERT INTO bank_returns(return_id,withdrawal_id,return_fee,reason,returned_at,recorded_at)"
            " VALUES(?,?,?,?,?,?)",
            (r["return_id"], r["withdrawal_id"], r.get("return_fee", "0"), r.get("reason"),
             r.get("returned_at"), r.get("recorded_at")),
        )

    def get_bank_return(self, conn, return_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM bank_returns WHERE return_id=?", (return_id,)).fetchone()

    # -------------------- 关账期间 --------------------
    def close_period(self, conn, country: str, period: str, closed_at: str, entry_count: int) -> None:
        conn.execute(
            "INSERT INTO closed_periods(country,period,closed_at,entry_count) VALUES(?,?,?,?)"
            " ON CONFLICT(country,period) DO NOTHING",
            (country, period, closed_at, entry_count),
        )

    def get_closed_period(self, conn, country: str, period: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM closed_periods WHERE country=? AND period=?",
                            (country, period)).fetchone()

    def closed_periods_list(self, conn, country: str) -> list[sqlite3.Row]:
        return conn.execute("SELECT * FROM closed_periods WHERE country=? ORDER BY period",
                            (country,)).fetchall()

    def period_entry_counts(self, conn, country: str) -> dict[str, int]:
        rows = conn.execute(
            "SELECT period, COUNT(*) AS c FROM ledger_entries WHERE country=? GROUP BY period",
            (country,),
        ).fetchall()
        return {r["period"]: int(r["c"]) for r in rows}

    # -------------------- 年度返点重算 --------------------
    def insert_rebate_recalc(self, conn, r: dict) -> None:
        conn.execute(
            "INSERT INTO rebate_recalcs(recalc_id,country,year,resolved_period,adjustments_json,"
            " recalculated_at,recorded_at) VALUES(?,?,?,?,?,?,?)",
            (r["recalc_id"], r["country"], r["year"], r["resolved_period"],
             json.dumps(r.get("adjustments") or []), r.get("recalculated_at"), r.get("recorded_at")),
        )

    def get_rebate_recalc(self, conn, recalc_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM rebate_recalcs WHERE recalc_id=?",
                            (recalc_id,)).fetchone()

    # -------------------- 审计快照 --------------------
    def pending_unprocessed_events(self, conn) -> list[sqlite3.Row]:
        return conn.execute(
            "SELECT * FROM pending_order_events WHERE processed=0 ORDER BY seq").fetchall()
