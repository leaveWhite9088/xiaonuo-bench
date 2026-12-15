# -*- coding: utf-8 -*-
"""数据库表结构与 **在线非破坏性迁移**。

演进铁律（后续轮次同样适用）：
  * 永不 ``DROP TABLE`` / 永不清空老数据；所有表用 ``CREATE TABLE IF NOT EXISTS``；
  * 新增列统一登记在 ``EXPECTED_COLUMNS``，启动时用 ``PRAGMA table_info`` 探测后
    ``ALTER TABLE ... ADD COLUMN`` 幂等补齐——老库（含前序轮次已落盘的订单、在途款、
    总账）无需停机即可直接被新版本接管；
  * 金额列一律是 **整数微单位**（见 money.py），保证 SQL 侧聚合精确。
"""
from __future__ import annotations

SCHEMA_DDL: tuple[str, ...] = (
    # ---------- 组织树（版本化，双时间线） ----------
    """
    CREATE TABLE IF NOT EXISTS org_nodes (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        change_id          TEXT UNIQUE,
        node_id            TEXT NOT NULL,
        node_type          TEXT NOT NULL,
        parent_id          TEXT,
        country            TEXT,
        effective_from     TEXT,
        effective_from_ts  INTEGER NOT NULL,
        effective_to       TEXT,
        effective_to_ts    INTEGER,
        recorded_at        TEXT,
        recorded_at_ts     INTEGER NOT NULL,
        metadata           TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_org_node ON org_nodes(node_id, effective_from_ts, recorded_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_org_parent ON org_nodes(parent_id)",
    # ---------- 门店营业状态事件 ----------
    """
    CREATE TABLE IF NOT EXISTS store_status_events (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id           TEXT UNIQUE,
        store_id           TEXT NOT NULL,
        status             TEXT NOT NULL,
        reason             TEXT,
        effective_from     TEXT,
        effective_from_ts  INTEGER NOT NULL,
        recorded_at        TEXT,
        recorded_at_ts     INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_store_status ON store_status_events(store_id, effective_from_ts, recorded_at_ts)",
    # ---------- 骑手档案（版本化） ----------
    """
    CREATE TABLE IF NOT EXISTS riders (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        rider_id           TEXT NOT NULL,
        agent_id           TEXT,
        country            TEXT,
        tier               TEXT NOT NULL,
        effective_from     TEXT,
        effective_from_ts  INTEGER NOT NULL,
        recorded_at        TEXT,
        recorded_at_ts     INTEGER NOT NULL,
        UNIQUE(rider_id, effective_from_ts, recorded_at_ts)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_riders ON riders(rider_id, effective_from_ts, recorded_at_ts)",
    # ---------- 国家清结算规则 ----------
    """
    CREATE TABLE IF NOT EXISTS country_rules (
        id                     INTEGER PRIMARY KEY AUTOINCREMENT,
        rule_id                TEXT UNIQUE NOT NULL,
        country                TEXT NOT NULL,
        settlement_currency    TEXT NOT NULL,
        currency_decimals      INTEGER NOT NULL,
        effective_from         TEXT,
        effective_from_ts      INTEGER NOT NULL,
        effective_to           TEXT,
        effective_to_ts        INTEGER,
        published_at           TEXT,
        published_at_ts        INTEGER NOT NULL,
        tax_mode               TEXT NOT NULL,
        default_tax_rate       TEXT NOT NULL,
        category_tax_rates     TEXT NOT NULL,
        settlement_delay_days  INTEGER NOT NULL DEFAULT 0,
        commission_tiers       TEXT NOT NULL,
        annual_rebate_tiers    TEXT NOT NULL,
        ext_config             TEXT NOT NULL,
        raw                    TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_rules_country ON country_rules(country, effective_from_ts, published_at_ts)",
    # ---------- 订单主表（一单一行，结算结果内联） ----------
    """
    CREATE TABLE IF NOT EXISTS orders (
        order_id                TEXT PRIMARY KEY,
        create_event_id         TEXT,
        channel                 TEXT,
        country                 TEXT NOT NULL,
        store_id                TEXT NOT NULL,
        rider_id                TEXT,
        order_currency          TEXT,
        lines                   TEXT NOT NULL,
        tax_charged             TEXT,
        coupons                 TEXT,
        delivery_pricing        TEXT NOT NULL,
        customer_paid           TEXT NOT NULL,
        fx_rate                 TEXT,
        ordered_at              TEXT,
        ordered_at_ts           INTEGER NOT NULL,
        recorded_at             TEXT,
        recorded_at_ts          INTEGER NOT NULL,
        status                  TEXT NOT NULL,
        settled_at              TEXT,
        settled_at_ts           INTEGER,
        settled_recorded_at     TEXT,
        settled_recorded_at_ts  INTEGER,
        rule_id                 TEXT,
        rule_snapshot           TEXT,
        settlement_currency     TEXT,
        currency_decimals       INTEGER,
        fx_rate_used            TEXT,
        merchant_id             TEXT,
        agent_id                TEXT,
        rider_agent_id          TEXT,
        cancel_stage            TEXT,
        fault_party             TEXT,
        tax_breakdown           TEXT,
        splits                  TEXT,
        funds_stage             TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)",
    "CREATE INDEX IF NOT EXISTS idx_orders_country ON orders(country, settled_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_orders_store ON orders(store_id)",
    # ---------- 订单事件流（幂等去重 + 乱序暂存二合一） ----------
    """
    CREATE TABLE IF NOT EXISTS order_events (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id        TEXT UNIQUE,
        order_id        TEXT NOT NULL,
        event_type      TEXT NOT NULL,
        payload         TEXT NOT NULL,
        recorded_at     TEXT,
        recorded_at_ts  INTEGER NOT NULL,
        applied_at_ts   INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_order_events_pending ON order_events(order_id, applied_at_ts)",
    # ---------- 五方总账（不可变分录） ----------
    """
    CREATE TABLE IF NOT EXISTS ledger_entries (
        id                   INTEGER PRIMARY KEY,
        entry_id             TEXT,
        order_id             TEXT,
        entry_type           TEXT NOT NULL,
        period               TEXT,
        currency             TEXT NOT NULL,
        country              TEXT,
        merchant_id          TEXT,
        agent_id             TEXT,
        rider_id             TEXT,
        store_id             TEXT,
        merchant_delta       INTEGER NOT NULL DEFAULT 0,
        platform_delta       INTEGER NOT NULL DEFAULT 0,
        agent_delta          INTEGER NOT NULL DEFAULT 0,
        rider_delta          INTEGER NOT NULL DEFAULT 0,
        tax_delta            INTEGER NOT NULL DEFAULT 0,
        customer_cash_delta  INTEGER NOT NULL DEFAULT 0,
        occurred_at          TEXT,
        occurred_at_ts       INTEGER NOT NULL,
        recorded_at          TEXT,
        recorded_at_ts       INTEGER NOT NULL,
        release_due_at_ts    INTEGER,
        released_at_ts       INTEGER,
        release_id           TEXT,
        needs_release        INTEGER NOT NULL DEFAULT 1,
        rule_id              TEXT,
        explanation          TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ledger_order ON ledger_entries(order_id, recorded_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_ledger_release ON ledger_entries(country, released_at_ts, release_due_at_ts)",
    # ---------- 资金池过账明细（账户余额聚合的唯一来源） ----------
    """
    CREATE TABLE IF NOT EXISTS postings (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_ref          INTEGER NOT NULL,
        order_id           TEXT,
        entity_id          TEXT NOT NULL,
        currency           TEXT NOT NULL,
        amount             INTEGER NOT NULL,
        entry_type         TEXT NOT NULL,
        country            TEXT,
        occurred_at_ts     INTEGER NOT NULL,
        recorded_at_ts     INTEGER NOT NULL,
        release_due_at_ts  INTEGER,
        released_at_ts     INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_postings_entity ON postings(entity_id, currency, recorded_at_ts, released_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_postings_release ON postings(country, released_at_ts, release_due_at_ts)",
    # ---------- 商家月度累计不含税成交额（阶梯档位匹配） ----------
    """
    CREATE TABLE IF NOT EXISTS merchant_gmv (
        merchant_id  TEXT NOT NULL,
        period       TEXT NOT NULL,
        currency     TEXT NOT NULL,
        gmv_micro    INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (merchant_id, period, currency)
    )
    """,
    # ---------- 担保期释放批次 ----------
    """
    CREATE TABLE IF NOT EXISTS releases (
        release_id              TEXT PRIMARY KEY,
        country                 TEXT,
        release_until           TEXT,
        release_until_ts        INTEGER NOT NULL,
        recorded_at             TEXT,
        recorded_at_ts          INTEGER NOT NULL,
        released_orders_count   INTEGER NOT NULL DEFAULT 0
    )
    """,
    # ---------- 联合营销活动池（版本化） ----------
    """
    CREATE TABLE IF NOT EXISTS campaigns (
        id                 INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id        TEXT NOT NULL,
        country            TEXT,
        currency           TEXT NOT NULL,
        budget_cap         TEXT NOT NULL,
        budget_cap_micro   INTEGER NOT NULL,
        platform_ratio     TEXT NOT NULL,
        agent_ratio        TEXT NOT NULL,
        merchant_ratio     TEXT NOT NULL,
        min_order_amount   TEXT NOT NULL,
        allowed_categories TEXT,
        effective_from     TEXT,
        effective_from_ts  INTEGER NOT NULL,
        effective_to       TEXT,
        effective_to_ts    INTEGER,
        recorded_at        TEXT,
        recorded_at_ts     INTEGER NOT NULL,
        UNIQUE(campaign_id, effective_from_ts, recorded_at_ts)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_campaigns ON campaigns(campaign_id, effective_from_ts, recorded_at_ts)",
    # ---------- 活动预算流水（消耗为正、退还为负，支撑 as_of 还原） ----------
    """
    CREATE TABLE IF NOT EXISTS campaign_ledger (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        campaign_id     TEXT NOT NULL,
        order_id        TEXT,
        coupon_id       TEXT,
        amount_micro    INTEGER NOT NULL,
        kind            TEXT NOT NULL,
        occurred_at_ts  INTEGER NOT NULL,
        recorded_at_ts  INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_campaign_ledger ON campaign_ledger(campaign_id, recorded_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_campaign_ledger_order ON campaign_ledger(order_id)",
    # ---------- 单次核销优惠券 ----------
    """
    CREATE TABLE IF NOT EXISTS coupons (
        coupon_id           TEXT PRIMARY KEY,
        campaign_id         TEXT,
        discount_amount     TEXT NOT NULL,
        platform_ratio      TEXT,
        agent_ratio         TEXT,
        merchant_ratio      TEXT,
        allowed_categories  TEXT,
        user_id             TEXT,
        expires_at          TEXT,
        expires_at_ts       INTEGER,
        status              TEXT NOT NULL,
        used_order_id       TEXT,
        used_at_ts          INTEGER,
        recorded_at         TEXT,
        recorded_at_ts      INTEGER NOT NULL
    )
    """,
    # ---------- 商家/门店专属协议 ----------
    """
    CREATE TABLE IF NOT EXISTS contracts (
        id                     INTEGER PRIMARY KEY AUTOINCREMENT,
        contract_id            TEXT UNIQUE NOT NULL,
        target_id              TEXT NOT NULL,
        target_type            TEXT NOT NULL,
        commission_tiers       TEXT,
        settlement_delay_days  INTEGER,
        effective_from         TEXT,
        effective_from_ts      INTEGER NOT NULL,
        effective_to           TEXT,
        effective_to_ts        INTEGER,
        recorded_at            TEXT,
        recorded_at_ts         INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_contracts ON contracts(target_id, target_type, effective_from_ts)",
    # ---------- 售后退款 ----------
    """
    CREATE TABLE IF NOT EXISTS refunds (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        refund_id         TEXT UNIQUE,
        event_id          TEXT,
        order_id          TEXT NOT NULL,
        reason            TEXT NOT NULL,
        status            TEXT NOT NULL,
        total_micro       INTEGER NOT NULL DEFAULT 0,
        goods_micro       INTEGER NOT NULL DEFAULT 0,
        delivery_micro    INTEGER NOT NULL DEFAULT 0,
        tax_micro         INTEGER NOT NULL DEFAULT 0,
        payload           TEXT NOT NULL,
        refunded_at       TEXT,
        refunded_at_ts    INTEGER NOT NULL,
        recorded_at       TEXT,
        recorded_at_ts    INTEGER NOT NULL,
        applied_at_ts     INTEGER,
        entry_ref         INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, recorded_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_refunds_pending ON refunds(order_id, applied_at_ts)",
    # ---------- 投诉争议 ----------
    """
    CREATE TABLE IF NOT EXISTS disputes (
        dispute_id               TEXT PRIMARY KEY,
        order_id                 TEXT,
        merchant_id              TEXT NOT NULL,
        currency                 TEXT NOT NULL,
        freeze_micro             INTEGER NOT NULL DEFAULT 0,
        status                   TEXT NOT NULL,
        verdict                  TEXT,
        penalty_micro            INTEGER NOT NULL DEFAULT 0,
        merchant_penalty_ratio   TEXT,
        reason                   TEXT,
        opened_at                TEXT,
        opened_at_ts             INTEGER NOT NULL,
        recorded_at              TEXT,
        recorded_at_ts           INTEGER NOT NULL,
        resolved_at              TEXT,
        resolved_at_ts           INTEGER,
        resolved_recorded_at_ts  INTEGER,
        resolve_event_id         TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_disputes_merchant ON disputes(merchant_id, currency, recorded_at_ts)",
    # ---------- 增值服务费 ----------
    """
    CREATE TABLE IF NOT EXISTS value_added_charges (
        charge_id           TEXT PRIMARY KEY,
        merchant_id         TEXT NOT NULL,
        country             TEXT,
        currency            TEXT NOT NULL,
        service_type        TEXT,
        amount_ex_tax_micro INTEGER NOT NULL,
        tax_micro           INTEGER NOT NULL,
        occurred_at         TEXT,
        occurred_at_ts      INTEGER NOT NULL,
        recorded_at         TEXT,
        recorded_at_ts      INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_vas_merchant ON value_added_charges(merchant_id, currency, occurred_at_ts)",
    # ---------- 骑手补贴调整 ----------
    """
    CREATE TABLE IF NOT EXISTS delivery_adjustments (
        adjustment_id    TEXT PRIMARY KEY,
        order_id         TEXT NOT NULL,
        currency         TEXT,
        extra_micro      INTEGER NOT NULL,
        platform_micro   INTEGER NOT NULL,
        agent_micro      INTEGER NOT NULL,
        reason           TEXT,
        occurred_at      TEXT,
        occurred_at_ts   INTEGER NOT NULL,
        recorded_at      TEXT,
        recorded_at_ts   INTEGER NOT NULL
    )
    """,
    # ---------- 佣金计提流水（支撑月度阶梯清算回补对账） ----------
    """
    CREATE TABLE IF NOT EXISTS commission_accruals (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id        TEXT,
        merchant_id     TEXT NOT NULL,
        country         TEXT,
        period          TEXT NOT NULL,
        currency        TEXT NOT NULL,
        kind            TEXT NOT NULL,
        platform_micro  INTEGER NOT NULL DEFAULT 0,
        agent_micro     INTEGER NOT NULL DEFAULT 0,
        occurred_at_ts  INTEGER NOT NULL,
        recorded_at_ts  INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_accruals ON commission_accruals(merchant_id, period, currency, recorded_at_ts)",
    # ---------- 月度阶梯清算批次 ----------
    """
    CREATE TABLE IF NOT EXISTS bracket_settlements (
        settlement_id              TEXT PRIMARY KEY,
        country                    TEXT,
        period                     TEXT NOT NULL,
        settled_at                 TEXT,
        settled_at_ts              INTEGER NOT NULL,
        recorded_at                TEXT,
        recorded_at_ts             INTEGER NOT NULL,
        adjusted_merchants_count   INTEGER NOT NULL DEFAULT 0,
        result                     TEXT NOT NULL
    )
    """,
    # ---------- 穿仓欠款追偿 ----------
    """
    CREATE TABLE IF NOT EXISTS clawbacks (
        clawback_id      TEXT PRIMARY KEY,
        merchant_id      TEXT NOT NULL,
        currency         TEXT NOT NULL,
        recovered_micro  INTEGER NOT NULL,
        remaining_micro  INTEGER NOT NULL,
        recorded_at      TEXT,
        recorded_at_ts   INTEGER NOT NULL
    )
    """,
    # ---------- 官方汇率牌价与换汇点差 ----------
    """
    CREATE TABLE IF NOT EXISTS fx_rates (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        base_currency       TEXT NOT NULL,
        quote_currency      TEXT NOT NULL,
        rate                TEXT NOT NULL,
        spread_bps          INTEGER NOT NULL DEFAULT 0,
        effective_date      TEXT NOT NULL,
        effective_date_ts   INTEGER NOT NULL,
        recorded_at         TEXT,
        recorded_at_ts      INTEGER NOT NULL,
        UNIQUE(base_currency, quote_currency, effective_date_ts)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_fx_rates ON fx_rates(base_currency, quote_currency, effective_date_ts, recorded_at_ts)",
    # ---------- 门店并购过户 ----------
    """
    CREATE TABLE IF NOT EXISTS store_transfers (
        transfer_id       TEXT PRIMARY KEY,
        store_id          TEXT NOT NULL,
        old_merchant_id   TEXT,
        new_merchant_id   TEXT NOT NULL,
        transfer_mode     TEXT NOT NULL,
        effective_from    TEXT,
        effective_from_ts INTEGER NOT NULL,
        recorded_at       TEXT,
        recorded_at_ts    INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_store_transfers ON store_transfers(store_id, effective_from_ts)",
    # ---------- 提现申请 ----------
    """
    CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id     TEXT PRIMARY KEY,
        entity_id         TEXT NOT NULL,
        amount_micro      INTEGER NOT NULL,
        currency          TEXT NOT NULL,
        payout_currency   TEXT NOT NULL,
        payout_micro      INTEGER NOT NULL,
        status            TEXT NOT NULL,
        requested_at      TEXT,
        requested_at_ts   INTEGER NOT NULL,
        recorded_at       TEXT,
        recorded_at_ts    INTEGER NOT NULL,
        reconciled_at_ts  INTEGER,
        returned_at_ts    INTEGER,
        return_id         TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_withdrawals ON withdrawals(entity_id, currency, recorded_at_ts)",
    "CREATE INDEX IF NOT EXISTS idx_withdrawals_payout ON withdrawals(entity_id, payout_currency, status)",
    # ---------- 银行回单 ----------
    """
    CREATE TABLE IF NOT EXISTS bank_statements (
        bank_txn_id             TEXT PRIMARY KEY,
        batch_id                TEXT,
        entity_id               TEXT NOT NULL,
        currency                TEXT NOT NULL,
        paid_micro              INTEGER NOT NULL,
        fee_micro               INTEGER NOT NULL,
        paid_at                 TEXT,
        paid_at_ts              INTEGER NOT NULL,
        status                  TEXT NOT NULL,
        matched_withdrawal_ids  TEXT,
        requested_withdrawal_ids TEXT,
        recorded_at             TEXT,
        recorded_at_ts          INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_bank_statements ON bank_statements(entity_id, currency, status)",
    # ---------- 银行退汇 ----------
    """
    CREATE TABLE IF NOT EXISTS bank_returns (
        return_id         TEXT PRIMARY KEY,
        withdrawal_id     TEXT NOT NULL,
        return_fee_micro  INTEGER NOT NULL,
        reason            TEXT,
        returned_at       TEXT,
        returned_at_ts    INTEGER NOT NULL,
        recorded_at       TEXT,
        recorded_at_ts    INTEGER NOT NULL
    )
    """,
    # ---------- 会计期间关账 ----------
    """
    CREATE TABLE IF NOT EXISTS closed_periods (
        country         TEXT NOT NULL,
        period          TEXT NOT NULL,
        closed_at       TEXT,
        closed_at_ts    INTEGER NOT NULL,
        entry_count     INTEGER NOT NULL DEFAULT 0,
        recorded_at_ts  INTEGER NOT NULL,
        PRIMARY KEY (country, period)
    )
    """,
    # ---------- 年度返点追溯重算 ----------
    """
    CREATE TABLE IF NOT EXISTS rebate_recalcs (
        recalc_id           TEXT PRIMARY KEY,
        country             TEXT,
        year                INTEGER NOT NULL,
        resolved_period     TEXT NOT NULL,
        result              TEXT NOT NULL,
        recalculated_at     TEXT,
        recalculated_at_ts  INTEGER NOT NULL,
        recorded_at_ts      INTEGER NOT NULL
    )
    """,
)

# 后续轮次新增列在此登记；启动时自动为老库补齐，存量数据零改动。
EXPECTED_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "org_nodes": (
        ("effective_to", "TEXT"),
        ("effective_to_ts", "INTEGER"),
        ("metadata", "TEXT"),
    ),
    "orders": (
        ("rule_snapshot", "TEXT"),
        ("rider_agent_id", "TEXT"),
        ("funds_stage", "TEXT"),
        ("cancel_stage", "TEXT"),
        ("fault_party", "TEXT"),
        # ---- Round 2 增量列：老库启动时自动补齐，存量订单零改动 ----
        ("contract_id", "TEXT"),
        ("settlement_facts", "TEXT"),
        ("refund_state", "TEXT"),
        ("coupon_state", "TEXT"),
    ),
    "ledger_entries": (
        ("needs_release", "INTEGER NOT NULL DEFAULT 1"),
        ("released_at_ts", "INTEGER"),
        ("release_id", "TEXT"),
        ("store_id", "TEXT"),
        ("country", "TEXT"),
        # ---- Round 2 增量列 ----
        ("source_kind", "TEXT"),
        ("source_id", "TEXT"),
    ),
    "postings": (
        ("released_at_ts", "INTEGER"),
        ("release_due_at_ts", "INTEGER"),
        ("country", "TEXT"),
    ),
    "commission_accruals": (
        # ---- Round 3 增量列：订单有效成交额与返点年度作用域 ----
        ("gmv_micro", "INTEGER NOT NULL DEFAULT 0"),
        ("recalc_year", "INTEGER"),
    ),
    "withdrawals": (
        ("reconciled_at_ts", "INTEGER"),
        ("returned_at_ts", "INTEGER"),
        ("return_id", "TEXT"),
    ),
}


def apply_schema(conn) -> None:
    """幂等建表 + 在线补列；绝不删表、绝不触碰存量行。"""
    for ddl in SCHEMA_DDL:
        conn.execute(ddl)

    for table, columns in EXPECTED_COLUMNS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for name, coltype in columns:
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {coltype}")
