# -*- coding: utf-8 -*-
"""数据库结构定义与在线平滑迁移。

红线：后续轮次启动时库里已有前序轮次的真实业务数据，
init_schema 只做幂等建表 / CREATE INDEX IF NOT EXISTS / ALTER TABLE ADD COLUMN，
严禁 DROP 清空业务表（清库只发生在评测方显式调用 /admin/reset 时）。
"""
from __future__ import annotations

import sqlite3

from money import parse_decimal

_SCHEMA_STATEMENTS = [
    # 组织节点双时态变更历史（rowid 即到达顺序，最新记录取 max(rowid)）
    """
    CREATE TABLE IF NOT EXISTS org_changes (
        change_id      TEXT PRIMARY KEY,
        node_id        TEXT NOT NULL,
        node_type      TEXT NOT NULL,
        parent_id      TEXT,
        country        TEXT,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL,
        metadata_json  TEXT NOT NULL DEFAULT '{}'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_org_changes_node ON org_changes(node_id)",
    # 门店营业状态事件
    """
    CREATE TABLE IF NOT EXISTS store_status_events (
        event_id       TEXT PRIMARY KEY,
        store_id       TEXT NOT NULL,
        status         TEXT NOT NULL,
        reason         TEXT,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_store_status_store ON store_status_events(store_id)",
    # 骑手档案变更历史（挂在区域代理名下）
    """
    CREATE TABLE IF NOT EXISTS rider_profiles (
        rider_id       TEXT NOT NULL,
        agent_id       TEXT,
        country        TEXT,
        tier           TEXT NOT NULL,
        effective_from TEXT NOT NULL,
        recorded_at    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rider_profiles_rider ON rider_profiles(rider_id)",
    # 国家清结算规则（按国家 + 生效区间多版本）
    """
    CREATE TABLE IF NOT EXISTS rules (
        rule_id                 TEXT PRIMARY KEY,
        country                 TEXT NOT NULL,
        settlement_currency     TEXT NOT NULL,
        currency_decimals       INTEGER NOT NULL,
        tax_mode                TEXT NOT NULL,
        default_tax_rate        TEXT NOT NULL,
        category_tax_rates_json TEXT NOT NULL DEFAULT '{}',
        settlement_delay_days   INTEGER NOT NULL DEFAULT 0,
        commission_tiers_json   TEXT NOT NULL DEFAULT '[]',
        annual_rebate_tiers_json TEXT NOT NULL DEFAULT '[]',
        ext_config_json         TEXT NOT NULL DEFAULT '{}',
        effective_from          TEXT NOT NULL,
        effective_to            TEXT,
        published_at            TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON rules(country)",
    # 订单主表（金额一律 TEXT 存十进制字符串）
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id             TEXT PRIMARY KEY,
        event_id             TEXT,
        channel              TEXT,
        country              TEXT NOT NULL,
        store_id             TEXT NOT NULL,
        rider_id             TEXT,
        merchant_id          TEXT,
        agent_id             TEXT,
        order_currency       TEXT,
        settlement_currency  TEXT,
        customer_paid        TEXT NOT NULL,
        goods_gross          TEXT,
        goods_net            TEXT,
        delivery_fee         TEXT,
        tax_total            TEXT,
        tax_breakdown_json   TEXT,
        payload_json         TEXT NOT NULL,
        status               TEXT NOT NULL,
        cancel_stage         TEXT,
        fault_party          TEXT,
        splits_json          TEXT,
        rule_id              TEXT,
        fx_rate              TEXT,
        ordered_at           TEXT NOT NULL,
        recorded_at          TEXT NOT NULL,
        settled_at           TEXT,
        settled_recorded_at  TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orders_merchant ON orders(merchant_id)",
    "CREATE INDEX IF NOT EXISTS idx_orders_country ON orders(country)",
    # 订单事件流水（幂等去重 + as_of 追溯）
    """
    CREATE TABLE IF NOT EXISTS order_events (
        event_id      TEXT PRIMARY KEY,
        order_id      TEXT NOT NULL,
        event_type    TEXT NOT NULL,
        payload_json  TEXT NOT NULL,
        occurred_at   TEXT,
        recorded_at   TEXT NOT NULL,
        status_after  TEXT,
        result_json   TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events(order_id)",
    # 乱序暂存：complete/cancel 先于 create 到达时挂账，create 落地后自动汇合
    """
    CREATE TABLE IF NOT EXISTS pending_events (
        event_id     TEXT PRIMARY KEY,
        order_id     TEXT NOT NULL,
        event_type   TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        occurred_at  TEXT,
        recorded_at  TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_pending_events_order ON pending_events(order_id)",
    # 五方分录账本（单笔订单全部变动之和恒等于顾客实付现金变动）
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        entry_id            TEXT PRIMARY KEY,
        order_id            TEXT NOT NULL,
        entry_type          TEXT NOT NULL,
        period              TEXT NOT NULL,
        country             TEXT,
        currency            TEXT NOT NULL,
        store_id            TEXT,
        merchant_id         TEXT,
        agent_id            TEXT,
        rider_id            TEXT,
        merchant_delta      TEXT NOT NULL,
        platform_delta      TEXT NOT NULL,
        agent_delta         TEXT NOT NULL,
        rider_delta         TEXT NOT NULL,
        tax_delta           TEXT NOT NULL,
        customer_cash_delta TEXT NOT NULL,
        occurred_at         TEXT NOT NULL,
        recorded_at         TEXT NOT NULL,
        explanation         TEXT,
        released            INTEGER NOT NULL DEFAULT 0,
        release_id          TEXT,
        release_recorded_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_merchant ON ledger_entries(merchant_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_agent ON ledger_entries(agent_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_rider ON ledger_entries(rider_id)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_release ON ledger_entries(released, country)",
    # 释放批次（幂等）
    """
    CREATE TABLE IF NOT EXISTS release_batches (
        release_id            TEXT PRIMARY KEY,
        country               TEXT NOT NULL,
        release_until         TEXT NOT NULL,
        recorded_at           TEXT NOT NULL,
        released_orders_count INTEGER NOT NULL
    )
    """,
    # 通用计数器（账本 entry_id 序列等）
    """
    CREATE TABLE IF NOT EXISTS counters (
        name  TEXT PRIMARY KEY,
        value INTEGER NOT NULL
    )
    """,
    # -------------------- Round 2 增量 --------------------
    # 联合营销活动预算池
    """
    CREATE TABLE IF NOT EXISTS campaigns (
        campaign_id             TEXT PRIMARY KEY,
        country                 TEXT,
        currency                TEXT NOT NULL,
        budget_cap              TEXT NOT NULL,
        platform_ratio          TEXT NOT NULL,
        agent_ratio             TEXT NOT NULL,
        merchant_ratio          TEXT NOT NULL,
        min_order_amount        TEXT,
        allowed_categories_json TEXT NOT NULL DEFAULT '[]',
        effective_from          TEXT,
        effective_to            TEXT,
        recorded_at             TEXT,
        budget_used             TEXT NOT NULL DEFAULT '0',
        orders_count            INTEGER NOT NULL DEFAULT 0
    )
    """,
    # 单次核销优惠券
    """
    CREATE TABLE IF NOT EXISTS coupons (
        coupon_id       TEXT PRIMARY KEY,
        campaign_id     TEXT NOT NULL,
        discount_amount TEXT NOT NULL,
        user_id         TEXT,
        expires_at      TEXT,
        status          TEXT NOT NULL DEFAULT 'ISSUED',
        used_order_id   TEXT,
        recorded_at     TEXT
    )
    """,
    # 商家/门店专属协议覆盖（门店协议 > 商家协议 > 国家规则）
    """
    CREATE TABLE IF NOT EXISTS contracts (
        contract_id           TEXT PRIMARY KEY,
        target_id             TEXT NOT NULL,
        target_type           TEXT NOT NULL,
        commission_tiers_json TEXT NOT NULL DEFAULT '[]',
        settlement_delay_days INTEGER,
        effective_from        TEXT,
        effective_to          TEXT,
        recorded_at           TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_contracts_target ON contracts(target_id)",
    # 售后退款流水（含累计轧差所需的组件分解）
    """
    CREATE TABLE IF NOT EXISTS refunds (
        refund_id            TEXT PRIMARY KEY,
        order_id             TEXT NOT NULL,
        event_id             TEXT,
        reason               TEXT NOT NULL,
        payload_json         TEXT NOT NULL,
        status               TEXT NOT NULL,
        total_refund         TEXT NOT NULL,
        items_gross          TEXT,
        items_net            TEXT,
        tax                  TEXT,
        delivery             TEXT,
        platform_comm_claw   TEXT,
        agent_comm_claw      TEXT,
        rider_claw           TEXT,
        platform_extra       TEXT,
        tax_by_category_json TEXT,
        refunded_at          TEXT,
        recorded_at          TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id)",
    # 骑手补贴调整
    """
    CREATE TABLE IF NOT EXISTS delivery_adjustments (
        adjustment_id TEXT PRIMARY KEY,
        order_id      TEXT NOT NULL,
        extra         TEXT NOT NULL,
        platform_share TEXT,
        agent_share   TEXT,
        reason        TEXT,
        occurred_at   TEXT,
        recorded_at   TEXT
    )
    """,
    # 投诉争议与仲裁
    """
    CREATE TABLE IF NOT EXISTS disputes (
        dispute_id         TEXT PRIMARY KEY,
        order_id           TEXT,
        merchant_id        TEXT NOT NULL,
        currency           TEXT NOT NULL,
        freeze_amount      TEXT NOT NULL,
        reason             TEXT,
        status             TEXT NOT NULL,
        verdict            TEXT,
        penalty_total      TEXT,
        opened_at          TEXT,
        recorded_at        TEXT,
        resolved_at        TEXT,
        resolve_recorded_at TEXT
    )
    """,
    # 增值服务费扣收
    """
    CREATE TABLE IF NOT EXISTS value_added_charges (
        charge_id      TEXT PRIMARY KEY,
        merchant_id    TEXT NOT NULL,
        country        TEXT,
        currency       TEXT NOT NULL,
        service_type   TEXT,
        amount_ex_tax  TEXT NOT NULL,
        tax_rate       TEXT NOT NULL,
        tax_amount     TEXT NOT NULL,
        total_charged  TEXT NOT NULL,
        debt_incurred  TEXT NOT NULL,
        occurred_at    TEXT,
        recorded_at    TEXT
    )
    """,
    # 穿仓欠款主动追偿
    """
    CREATE TABLE IF NOT EXISTS clawbacks (
        clawback_id      TEXT PRIMARY KEY,
        merchant_id      TEXT NOT NULL,
        currency         TEXT NOT NULL,
        recovered_amount TEXT NOT NULL,
        remaining_debt   TEXT NOT NULL,
        recorded_at      TEXT
    )
    """,
    # 月度超额累进阶梯清算批次
    """
    CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id     TEXT PRIMARY KEY,
        country           TEXT NOT NULL,
        period            TEXT NOT NULL,
        adjustments_json  TEXT NOT NULL,
        settled_at        TEXT,
        recorded_at       TEXT
    )
    """,
    # 账户资金池变动流水（append-only；余额 = 分池求和，as_of 可重放）
    """
    CREATE TABLE IF NOT EXISTS account_movements (
        entity_id   TEXT NOT NULL,
        currency    TEXT NOT NULL,
        bucket      TEXT NOT NULL,
        delta       TEXT NOT NULL,
        ref_kind    TEXT,
        ref_id      TEXT,
        recorded_at TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_movements_entity ON account_movements(entity_id, currency)",
    # -------------------- Round 3 增量 --------------------
    # 货币对中间牌价与换汇点差
    """
    CREATE TABLE IF NOT EXISTS fx_rates (
        base_currency   TEXT NOT NULL,
        quote_currency  TEXT NOT NULL,
        rate            TEXT NOT NULL,
        spread_bps      INTEGER NOT NULL DEFAULT 0,
        effective_date  TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        PRIMARY KEY (base_currency, quote_currency, effective_date)
    )
    """,
    # 门店并购过户（CLEAN_CUTOFF / ASSUME_LIABILITIES）
    """
    CREATE TABLE IF NOT EXISTS store_transfers (
        transfer_id     TEXT PRIMARY KEY,
        store_id        TEXT NOT NULL,
        new_merchant_id TEXT NOT NULL,
        transfer_mode   TEXT NOT NULL,
        effective_from  TEXT NOT NULL,
        recorded_at     TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_transfers_store ON store_transfers(store_id)",
    # 多主体提现单
    """
    CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id   TEXT PRIMARY KEY,
        entity_id       TEXT NOT NULL,
        amount          TEXT NOT NULL,
        currency        TEXT NOT NULL,
        payout_currency TEXT NOT NULL,
        payout_amount   TEXT NOT NULL,
        fx_rate_used    TEXT,
        status          TEXT NOT NULL,
        requested_at    TEXT,
        recorded_at     TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_withdrawals_entity ON withdrawals(entity_id, status)",
    # 银行回单（含未匹配暂存 UNMATCHED）
    """
    CREATE TABLE IF NOT EXISTS bank_statements (
        bank_txn_id                TEXT PRIMARY KEY,
        batch_id                   TEXT,
        entity_id                  TEXT NOT NULL,
        currency                   TEXT NOT NULL,
        paid_amount                TEXT NOT NULL,
        bank_fee                   TEXT NOT NULL,
        paid_at                    TEXT,
        status                     TEXT NOT NULL,
        withdrawal_ids_json        TEXT,
        matched_withdrawal_ids_json TEXT,
        recorded_at                TEXT
    )
    """,
    # 银行退汇冲正
    """
    CREATE TABLE IF NOT EXISTS bank_returns (
        return_id     TEXT PRIMARY KEY,
        withdrawal_id TEXT NOT NULL,
        return_fee    TEXT NOT NULL,
        reason        TEXT,
        returned_at   TEXT,
        recorded_at   TEXT
    )
    """,
    # 会计期间关账封存
    """
    CREATE TABLE IF NOT EXISTS closed_periods (
        country     TEXT NOT NULL,
        period      TEXT NOT NULL,
        closed_at   TEXT NOT NULL,
        entry_count INTEGER NOT NULL,
        PRIMARY KEY (country, period)
    )
    """,
    # 年度返点追溯重算批次（幂等）
    """
    CREATE TABLE IF NOT EXISTS rebate_recalcs (
        recalc_id        TEXT PRIMARY KEY,
        country          TEXT NOT NULL,
        year             INTEGER NOT NULL,
        resolved_period  TEXT NOT NULL,
        adjustments_json TEXT NOT NULL,
        recalculated_at  TEXT
    )
    """,
]


# Round 2 订单表在线增量列（老库平滑升级，不删表）
_ORDER_ROUND2_COLUMNS = [
    ("commission_base", "commission_base TEXT"),          # 有效抽成基数（不含税商品净额，默认扣商家自担券）
    ("platform_comm", "platform_comm TEXT"),              # 本单实收平台佣金（超额累进）
    ("agent_comm", "agent_comm TEXT"),                    # 本单实收代理佣金（超额累进）
    ("refunded_net_total", "refunded_net_total TEXT"),    # 累计已退商品净额
    ("refunded_delivery_total", "refunded_delivery_total TEXT"),
    ("refunded_items_gross_total", "refunded_items_gross_total TEXT"),
    ("line_refunds_json", "line_refunds_json TEXT"),      # 每行累计已退（顾客价口径）
    ("coupon_json", "coupon_json TEXT"),                  # 下单时解析后的券与出资比例快照
    ("merchant_discount", "merchant_discount TEXT"),      # 商家自担优惠（冲减税基与成交对价）
    ("subsidy_platform", "subsidy_platform TEXT"),        # 平台补贴（计入活动预算）
    ("subsidy_agent", "subsidy_agent TEXT"),              # 代理补贴（计入活动预算）
    ("contract_id", "contract_id TEXT"),                  # 命中的专属协议
    ("delay_days", "delay_days INTEGER"),                 # 解析后的担保天数（协议覆盖优先）
]


# Round 3 账本在线增量列
_LEDGER_ROUND3_COLUMNS = [
    ("ref_tag", "ref_tag TEXT"),                          # 追溯标记（如 year:2026 / period:2026-01）
]


def init_schema(conn: sqlite3.Connection) -> None:
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)
    for column, ddl in _ORDER_ROUND2_COLUMNS:
        ensure_column(conn, "orders", column, ddl)
    for column, ddl in _LEDGER_ROUND3_COLUMNS:
        ensure_column(conn, "ledger_entries", column, ddl)
    _replay_movements_if_empty(conn)


def _replay_movements_if_empty(conn: sqlite3.Connection) -> None:
    """老库（Round 1 数据）在线升级：一次性把既有账本重放为账户资金池流水。

    仅在 account_movements 为空且账本非空时执行，幂等安全；
    重放使用原业务 recorded_at，保证 as_of 历史时点还原一致。
    """
    has_movements = conn.execute("SELECT 1 FROM account_movements LIMIT 1").fetchone()
    if has_movements:
        return
    rows = conn.execute(
        "SELECT * FROM ledger_entries ORDER BY rowid"
    ).fetchall()
    if not rows:
        return
    parties = (
        ("merchant_id", "merchant_delta"),
        ("agent_id", "agent_delta"),
        ("rider_id", "rider_delta"),
    )
    for row in rows:
        targets = [(row[k], row[d]) for k, d in parties if row[k]]
        targets.append(("PLATFORM", row["platform_delta"]))
        for entity, delta in targets:
            if parse_decimal(delta) == 0:
                continue
            conn.execute(
                """INSERT INTO account_movements (entity_id, currency, bucket, delta, ref_kind, ref_id, recorded_at)
                   VALUES (?, ?, 'PENDING', ?, 'MIGRATION', ?, ?)""",
                (entity, row["currency"], delta, row["entry_id"], row["recorded_at"]),
            )
            if row["released"]:
                conn.execute(
                    """INSERT INTO account_movements (entity_id, currency, bucket, delta, ref_kind, ref_id, recorded_at)
                       VALUES (?, ?, 'PENDING', ?, 'MIGRATION_RELEASE', ?, ?)""",
                    (entity, row["currency"], str(-parse_decimal(delta)), row["entry_id"],
                     row["release_recorded_at"] or row["recorded_at"]),
                )
                conn.execute(
                    """INSERT INTO account_movements (entity_id, currency, bucket, delta, ref_kind, ref_id, recorded_at)
                       VALUES (?, ?, 'SETTLED', ?, 'MIGRATION_RELEASE', ?, ?)""",
                    (entity, row["currency"], delta, row["entry_id"],
                     row["release_recorded_at"] or row["recorded_at"]),
                )


def ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """在线增量迁表：仅当列不存在时 ADD COLUMN（供后续轮次平滑升级使用）。"""
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
