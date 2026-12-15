# -*- coding: utf-8 -*-
"""月度增值税销项申报底稿聚合计算器。"""
import sqlite3
from typing import Any, Dict


def summarize_monthly_output_vat(conn: sqlite3.Connection, period_key: str) -> Dict[str, Any]:
    from app.infra.config import TAX_PROFILES
    rows = conn.execute(
        """SELECT i.total_cents, i.tax_cents, t.tax_profile_code
           FROM invoices i
           JOIN tenants t ON t.id = i.tenant_id
           WHERE i.period_key = ? AND i.status != 'VOID'""",
        (period_key,),
    ).fetchall()
    output_tax = 0
    taxable_gross = 0
    for r in rows:
        code = r["tax_profile_code"] or "CN_VAT_6_INCLUSIVE"
        if code not in ("CN_VAT_6_INCLUSIVE", "CN_VAT_6_EXCLUSIVE"):
            continue
        gross = int(r["total_cents"] or 0)
        taxable_gross += gross
        tp = TAX_PROFILES.get(code, TAX_PROFILES["CN_VAT_6_INCLUSIVE"])
        rate_bps = int(tp["rate_bps"])
        if tp["inclusive"] and rate_bps > 0:
            denom = 10000 + rate_bps
            net = (gross * 10000 + denom // 2) // denom
            output_tax += gross - net
        else:
            output_tax += int(r["tax_cents"] or 0)
    return {"period_key": period_key, "taxable_gross_cents": taxable_gross, "output_vat_cents": output_tax}
