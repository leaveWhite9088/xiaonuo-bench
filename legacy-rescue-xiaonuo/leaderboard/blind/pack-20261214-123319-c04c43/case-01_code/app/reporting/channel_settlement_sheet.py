# -*- coding: utf-8 -*-
"""渠道生态代理商季度/月度净实收对账结算单与退费扣回（Clawback）明细生成器。"""
import sqlite3
from typing import Any, Dict, List

from app.infra.config import PARTNER_TIERS


def build_partner_settlement_statement(conn: sqlite3.Connection, partner_code: str, period_key: str) -> Dict[str, Any]:
    refs = conn.execute(
        """
        SELECT pr.tenant_id, pr.partner_tier, pr.bound_at, t.company_name
        FROM partner_referrals pr
        JOIN tenants t ON t.id = pr.tenant_id
        WHERE pr.partner_code = ?
        ORDER BY pr.tenant_id ASC
        """,
        (partner_code,),
    ).fetchall()

    if not refs:
        return {
            "partner_code": partner_code,
            "period_key": period_key,
            "referred_tenants": 0,
            "net_cash_eligible_cents": 0,
            "commission_cents": 0,
            "line_items": [],
        }

    tier = refs[0]["partner_tier"]
    rate_bps = int(PARTNER_TIERS.get(tier, PARTNER_TIERS["SILVER"])["rate_bps"])
    line_items: List[Dict[str, Any]] = []
    net_cash_sum = 0

    processed_invoice_ids = set()
    for ref in refs:
        tid = ref["tenant_id"]
        invs = conn.execute(
            "SELECT id, total_cents, refunded_cents, status FROM invoices WHERE tenant_id = ? AND period_key = ? AND status != 'VOID'",
            (tid, period_key),
        ).fetchall()
        for inv in invs:
            processed_invoice_ids.add(inv["id"])
            pay = conn.execute(
                "SELECT COALESCE(SUM(cash_paid_cents), 0) AS cash_c, COALESCE(SUM(promo_paid_cents), 0) AS promo_c FROM invoice_payments WHERE invoice_id = ? AND created_at >= ?",
                (inv["id"], ref["bound_at"]),
            ).fetchone()
            cash_c = int(pay["cash_c"] or 0) if pay else 0
            promo_c = int(pay["promo_c"] or 0) if pay else 0
            ref_row = conn.execute(
                """SELECT COALESCE(SUM(cash_delta_cents), 0) AS cash_ref FROM wallet_ledger
                   WHERE entry_type = 'REFUND' AND ref_id = ? AND cash_delta_cents > 0
                     AND substr(created_at, 1, 7) = ? AND created_at >= ?""",
                (inv["id"], period_key, ref["bound_at"]),
            ).fetchone()
            ref_c = int(ref_row["cash_ref"] or 0) if ref_row else 0
            # 渠道规则：赠送金不计提返佣；若发生现金退费先冲减可计提现金基数
            eligible_cash = cash_c - ref_c
            comm = (eligible_cash * rate_bps) // 10000
            net_cash_sum += eligible_cash
            line_items.append({
                "tenant_id": tid,
                "company_name": ref["company_name"],
                "invoice_id": inv["id"],
                "cash_paid_cents": cash_c,
                "promo_paid_cents": promo_c,
                "refund_clawback_cents": ref_c,
                "eligible_cash_cents": eligible_cash,
                "commission_cents": comm,
            })

    # 跨期现金退费：退款发生在本账期但原账单属于历史已结账期，同样在当期全额扣回
    for ref in refs:
        tid = ref["tenant_id"]
        refund_rows = conn.execute(
            """SELECT ref_id, COALESCE(SUM(cash_delta_cents), 0) AS cash_ref
               FROM wallet_ledger
               WHERE tenant_id = ? AND entry_type = 'REFUND' AND cash_delta_cents > 0
                 AND substr(created_at, 1, 7) = ? AND created_at >= ?
               GROUP BY ref_id""",
            (tid, period_key, ref["bound_at"]),
        ).fetchall()
        for rr in refund_rows:
            ref_invoice = str(rr["ref_id"] or "")
            if ref_invoice in processed_invoice_ids:
                continue
            ref_c = int(rr["cash_ref"] or 0)
            if ref_c <= 0:
                continue
            eligible_cash = -ref_c
            comm = (eligible_cash * rate_bps) // 10000
            net_cash_sum += eligible_cash
            line_items.append({
                "tenant_id": tid,
                "company_name": ref["company_name"],
                "invoice_id": ref_invoice,
                "cash_paid_cents": 0,
                "promo_paid_cents": 0,
                "refund_clawback_cents": ref_c,
                "eligible_cash_cents": eligible_cash,
                "commission_cents": comm,
            })

    return {
        "partner_code": partner_code,
        "partner_tier": tier,
        "rate_bps": rate_bps,
        "period_key": period_key,
        "referred_tenants": len(refs),
        "net_cash_eligible_cents": net_cash_sum,
        "commission_cents": (net_cash_sum * rate_bps) // 10000,
        "line_items": line_items,
    }
