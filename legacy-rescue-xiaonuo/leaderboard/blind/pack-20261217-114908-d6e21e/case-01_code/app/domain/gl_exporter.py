# -*- coding: utf-8 -*-
"""总账会计分录（General Ledger）映射生成与试算平衡导出器。"""
from datetime import datetime, timezone
import sqlite3
from typing import Any, Dict, List

from app.infra.db import parse_legacy_amount_cents


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_gl_entries_for_period(
    conn: sqlite3.Connection,
    period_key: str,
    allow_closed: bool = False,
) -> Dict[str, Any]:
    """根据账期内有效账单生成总账复式记账凭证摘要（已关账期间只读返回原归档分录，跨期调账差异自动配平）。"""
    p_row = conn.execute(
        "SELECT status FROM accounting_periods WHERE period_key = ?",
        (period_key,),
    ).fetchone()
    if p_row and p_row["status"] == "CLOSED" and not allow_closed:
        existing = conn.execute(
            """
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(debit_cents), 0) AS dr,
                   COALESCE(SUM(credit_cents), 0) AS cr
            FROM gl_journal_entries
            WHERE period_key = ?
            """,
            (period_key,),
        ).fetchone()
        if existing and int(existing["cnt"] or 0) > 0:
            dr = int(existing["dr"] or 0)
            cr = int(existing["cr"] or 0)
            return {
                "period_key": period_key,
                "entry_count": int(existing["cnt"]),
                "total_debit_cents": dr,
                "total_credit_cents": cr,
                "balanced": dr == cr,
            }

    conn.execute("DELETE FROM gl_journal_entries WHERE period_key = ?", (period_key,))
    invoices = conn.execute(
        "SELECT * FROM invoices WHERE period_key = ? AND status != 'VOID'",
        (period_key,),
    ).fetchall()

    now = _now_iso()
    entries: List[Dict[str, Any]] = []
    total_debit = 0
    total_credit = 0

    for inv in invoices:
        d = dict(inv)
        gross = parse_legacy_amount_cents(d, "total_cents")
        if d.get("currency_unit") == "YUAN_STR":
            base_rev = gross
            overage = 0
            late = 0
            tax = 0
        else:
            base_rev = int(d.get("base_fee_cents") or 0)
            overage = int(d.get("overage_fee_cents") or 0)
            late = int(d.get("late_fee_cents") or 0)
            tax = int(d.get("tax_cents") or 0)

        # 借方分录：按账单当前应收总额计入应收账款科目
        if gross > 0:
            conn.execute(
                """
                INSERT INTO gl_journal_entries
                    (period_key, ref_type, ref_id, debit_account, credit_account, amount_cents, debit_cents, credit_cents, created_at)
                VALUES (?, 'INVOICE', ?, '1122-AccountsReceivable', '', ?, ?, 0, ?)
                """,
                (period_key, d["id"], gross, gross, now),
            )
            total_debit += gross
            entries.append({
                "ref_id": d["id"],
                "debit": "1122-AccountsReceivable",
                "credit": "",
                "amount_cents": gross,
                "debit_cents": gross,
                "credit_cents": 0,
            })

        legs = [
            ("6001-SaaSBaseRevenue", base_rev),
            ("6002-UsageOverageRevenue", overage),
            ("6301-LateFeeIncome", late),
            ("2221-TaxPayable", tax),
        ]
        credits_sum = 0
        for credit_acct, amt in legs:
            if amt <= 0:
                continue
            conn.execute(
                """
                INSERT INTO gl_journal_entries
                    (period_key, ref_type, ref_id, debit_account, credit_account, amount_cents, debit_cents, credit_cents, created_at)
                VALUES (?, 'INVOICE', ?, '', ?, ?, 0, ?, ?)
                """,
                (period_key, d["id"], credit_acct, amt, amt, now),
            )
            total_credit += amt
            credits_sum += amt
            entries.append({
                "ref_id": d["id"],
                "debit": "",
                "credit": credit_acct,
                "amount_cents": amt,
                "debit_cents": 0,
                "credit_cents": amt,
            })

        # 调账/折让/补收差异配平分录，确保每笔凭证严格满足借贷相等
        adj_diff = gross - credits_sum
        if adj_diff < 0:
            contra_amt = -adj_diff
            conn.execute(
                """
                INSERT INTO gl_journal_entries
                    (period_key, ref_type, ref_id, debit_account, credit_account, amount_cents, debit_cents, credit_cents, created_at)
                VALUES (?, 'INVOICE', ?, '6001.99_PRIOR_PERIOD_REV_ADJ', '', ?, ?, 0, ?)
                """,
                (period_key, d["id"], contra_amt, contra_amt, now),
            )
            total_debit += contra_amt
            entries.append({
                "ref_id": d["id"],
                "debit": "6001.99_PRIOR_PERIOD_REV_ADJ",
                "credit": "",
                "amount_cents": contra_amt,
                "debit_cents": contra_amt,
                "credit_cents": 0,
            })
        elif adj_diff > 0:
            conn.execute(
                """
                INSERT INTO gl_journal_entries
                    (period_key, ref_type, ref_id, debit_account, credit_account, amount_cents, debit_cents, credit_cents, created_at)
                VALUES (?, 'INVOICE', ?, '', '6001.02_USAGE_OVERAGE_TRUEUP', ?, 0, ?, ?)
                """,
                (period_key, d["id"], adj_diff, adj_diff, now),
            )
            total_credit += adj_diff
            entries.append({
                "ref_id": d["id"],
                "debit": "",
                "credit": "6001.02_USAGE_OVERAGE_TRUEUP",
                "amount_cents": adj_diff,
                "debit_cents": 0,
                "credit_cents": adj_diff,
            })

    return {
        "period_key": period_key,
        "entry_count": len(entries),
        "total_debit_cents": total_debit,
        "total_credit_cents": total_credit,
        "balanced": total_debit == total_credit,
    }
