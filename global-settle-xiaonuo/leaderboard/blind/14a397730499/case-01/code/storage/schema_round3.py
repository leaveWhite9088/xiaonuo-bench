# -*- coding: utf-8 -*-
"""Round 3（#29–#38）在线迁移：汇率牌价、关账期间、门店过户与在途款承接、提现、银行水单与退汇、年度重算。

原则不变：只加表、只加列、只回填新列；前两轮的老行一个都不改写（金额与归属原样保留）。
"""
from __future__ import annotations

import sqlite3

from storage.schema import add_columns, create_index

_V3_STATEMENTS = (
    # 多币种官方牌价与换汇点差：不可变版本（币种对 + 生效日期 + 知晓时间）
    """CREATE TABLE IF NOT EXISTS fx_rates (
        seq             INTEGER PRIMARY KEY AUTOINCREMENT,
        base_currency   TEXT NOT NULL,
        quote_currency  TEXT NOT NULL,
        rate            TEXT NOT NULL,
        spread_bps      INTEGER NOT NULL,
        effective_date  TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        content_hash    TEXT NOT NULL,
        UNIQUE(base_currency, quote_currency, effective_date, recorded_at))""",
    "CREATE INDEX IF NOT EXISTS idx_fx_rates_pair ON fx_rates(base_currency, quote_currency, effective_date, recorded_at)",

    # 已关账的会计期间（国家 × 期间）
    """CREATE TABLE IF NOT EXISTS closed_periods (
        country     TEXT NOT NULL,
        period      TEXT NOT NULL,
        closed_at   TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        entry_count INTEGER NOT NULL,
        PRIMARY KEY(country, period))""",

    # 门店并购过户：一次过户一条，按生效时间决定归属与责任
    """CREATE TABLE IF NOT EXISTS store_transfers (
        transfer_id     TEXT PRIMARY KEY,
        store_id        TEXT NOT NULL,
        old_merchant_id TEXT,
        new_merchant_id TEXT NOT NULL,
        transfer_mode   TEXT NOT NULL,
        effective_from  TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        content_hash    TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_store_transfers_store ON store_transfers(store_id, effective_from)",

    # 在途分录的承接记录（承债收购）：分录本身不改写，释放时按承接后的归属入账
    """CREATE TABLE IF NOT EXISTS entry_takeovers (
        entry_seq       INTEGER NOT NULL PRIMARY KEY,
        transfer_id     TEXT NOT NULL,
        from_merchant_id TEXT NOT NULL,
        to_merchant_id  TEXT NOT NULL,
        from_agent_id   TEXT,
        to_agent_id     TEXT,
        recorded_at     TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_entry_takeovers_merchant ON entry_takeovers(to_merchant_id)",

    # 提现单：本金在原结算币种下从 settled 划入 pending_withdrawal，核销后转入 withdrawn_total
    """CREATE TABLE IF NOT EXISTS withdrawals (
        withdrawal_id   TEXT PRIMARY KEY,
        entity_id       TEXT NOT NULL,
        country         TEXT NOT NULL,
        amount          TEXT NOT NULL,
        currency        TEXT NOT NULL,
        payout_currency TEXT NOT NULL,
        payout_amount   TEXT NOT NULL,
        fx_rate         TEXT NOT NULL,
        status          TEXT NOT NULL,
        requested_at    TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        reconciled_at   TEXT,
        returned_at     TEXT,
        return_id       TEXT,
        content_hash    TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_withdrawals_pending ON withdrawals(entity_id, payout_currency, status, requested_at)",

    # 银行水单：MATCHED / MISMATCH / UNMATCHED（乱序待补偿池）
    """CREATE TABLE IF NOT EXISTS bank_statements (
        bank_txn_id            TEXT PRIMARY KEY,
        batch_id               TEXT NOT NULL,
        entity_id              TEXT NOT NULL,
        currency               TEXT NOT NULL,
        paid_amount            TEXT NOT NULL,
        bank_fee               TEXT NOT NULL,
        paid_at                TEXT NOT NULL,
        withdrawal_ids         TEXT,
        status                 TEXT NOT NULL,
        matched_withdrawal_ids TEXT,
        matched_at             TEXT,
        recorded_at            TEXT NOT NULL,
        content_hash           TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_bank_statements_unmatched ON bank_statements(status, entity_id, currency)",

    # 银行退汇冲正
    """CREATE TABLE IF NOT EXISTS bank_returns (
        return_id     TEXT PRIMARY KEY,
        withdrawal_id TEXT NOT NULL UNIQUE,
        return_fee    TEXT NOT NULL,
        reason        TEXT,
        returned_at   TEXT NOT NULL,
        recorded_at   TEXT NOT NULL,
        entry_id      TEXT NOT NULL,
        content_hash  TEXT NOT NULL)""",

    # 年度返点与累进佣金追溯重算批次（recalc_id 幂等；response 留存供重放）
    """CREATE TABLE IF NOT EXISTS recalculations (
        recalc_id       TEXT PRIMARY KEY,
        country         TEXT NOT NULL,
        year            INTEGER NOT NULL,
        resolved_period TEXT NOT NULL,
        recalculated_at TEXT NOT NULL,
        recorded_at     TEXT NOT NULL,
        response        TEXT NOT NULL,
        content_hash    TEXT NOT NULL)""",
)


def migrate_round3(conn: sqlite3.Connection) -> None:
    for statement in _V3_STATEMENTS:
        conn.execute(statement)

    # source_period：调整类分录“所针对的月份”。月度阶梯清算与年度重算共用它累计已调整金额，
    # 无论这笔调整最终落在哪个（未关账的）会计期间入账。
    add_columns(conn, "ledger_entries", {"source_period": "TEXT"})
    conn.execute(
        "UPDATE ledger_entries SET source_period = period"
        " WHERE entry_type = 'ADJUSTMENT' AND source_period IS NULL"
    )
    create_index(conn, "idx_ledger_adjustments", "ledger_entries",
                 "entry_type, merchant_id, source_period, currency")
