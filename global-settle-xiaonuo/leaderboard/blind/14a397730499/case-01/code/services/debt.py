# -*- coding: utf-8 -*-
"""穿仓欠款主动追偿（#24）。

欠款从哪来：任何扣款（售后退款、争议罚没、增值扣费、负数担保款结转）一旦超过商家可用已入账资金，
缺口就由 AccountService.collect 自动转入 debt_balance，此时 available_balance 为 0。
欠款怎么还：一切入账（担保释放、清算调整）都先冲抵欠款；本接口在此基础上主动追偿——
把该商家名下已满担保期的待结算款立即提前结转，连同账上可用资金一并还债。
"""
from __future__ import annotations

import sqlite3

from core import money as m
from core import timeutil as tu
from core import validate as v
from core.errors import conflict
from core.hashing import content_hash
from db import fault_checkpoint
from services.accounts import AccountService
from services.ledger import LedgerService


class DebtService:
    def __init__(self, ledger: LedgerService, accounts: AccountService, rules) -> None:
        self.ledger = ledger
        self.accounts = accounts
        self.rules = rules

    def clawback(self, conn: sqlite3.Connection, payload: dict) -> dict:
        clawback_id = v.require_str(payload, "clawback_id")
        merchant_id = v.require_str(payload, "merchant_id")
        currency = v.optional_code(payload, "currency")
        recorded_at = v.require_time(payload, "recorded_at")
        chash = content_hash(payload, exclude=("recorded_at",))
        decimals = self.rules.decimals_for(conn, currency)

        existing = conn.execute("SELECT * FROM clawbacks WHERE clawback_id=?", (clawback_id,)).fetchone()
        if existing is not None:
            if existing["content_hash"] != chash:
                raise conflict("CLAWBACK_CONFLICT", f"追偿单 {clawback_id} 已存在且内容不同")
            return {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                    "recovered_amount": existing["recovered_amount"], "remaining_debt": existing["remaining_debt"],
                    "duplicate": True}

        debt_before = self.accounts.current(conn, merchant_id, currency).debt
        # 1) 已满担保期的待结算款立即提前结转（入账时自动优先冲抵欠款）
        seqs, _ = self.ledger.find_releasable(
            conn, None, tu.key(recorded_at), merchant_id=merchant_id, currency=currency
        )
        self.ledger.release_entries(conn, seqs, clawback_id, recorded_at)
        # 2) 账上可用已结算资金一并还债；填平欠款后多余部分才恢复为可提现
        balance = self.accounts.current(conn, merchant_id, currency)
        self.accounts.repay(conn, merchant_id, currency, balance.debt, ref=("CLAWBACK", clawback_id), recorded_at=recorded_at)
        debt_after = self.accounts.current(conn, merchant_id, currency).debt
        fault_checkpoint("CLAWBACK_POSTED")
        conn.execute(
            "INSERT INTO clawbacks(clawback_id, merchant_id, currency, recorded_at, recovered_amount, remaining_debt,"
            " content_hash) VALUES (?,?,?,?,?,?,?)",
            (clawback_id, merchant_id, currency, tu.key(recorded_at), str(debt_before - debt_after), str(debt_after), chash),
        )
        return {"ok": True, "clawback_id": clawback_id, "merchant_id": merchant_id,
                "recovered_amount": m.fmt_money(debt_before - debt_after, decimals),
                "remaining_debt": m.fmt_money(debt_after, decimals), "duplicate": False}
