# -*- coding: utf-8 -*-
"""渠道代理商返佣清分引擎：严格按客户实际现金净回款计提，剔除赠送金与已退款部分。"""
from datetime import datetime, timezone
import sqlite3
import uuid
from typing import Any, Dict, List

from app.domain.money import apply_bps
from app.infra.config import PARTNER_TIERS
from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _signed_apply_bps(amount_cents: int, bps: int) -> int:
    if amount_cents >= 0:
        return apply_bps(amount_cents, bps)
    return -apply_bps(-amount_cents, bps)


def calculate_period_partner_commissions(
    conn: sqlite3.Connection,
    period_key: str,
) -> List[Dict[str, Any]]:
    """按账期汇总各渠道名下绑定生效后租户的现金净实收并生成返佣记录（保留跨期退单负向冲抵并保护已打款记录）。"""
    refs = conn.execute(
        "SELECT partner_code, tenant_id, partner_tier, bound_at FROM partner_referrals ORDER BY partner_code ASC"
    ).fetchall()
    if not refs:
        return []

    by_partner: Dict[str, Dict[str, Any]] = {}
    for r in refs:
        pcode = r["partner_code"]
        entry = by_partner.setdefault(pcode, {"tier": r["partner_tier"], "tenants": []})
        entry["tenants"].append(r["tenant_id"])

    now = _now_iso()
    results: List[Dict[str, Any]] = []

    for pcode, info in sorted(by_partner.items()):
        existing = conn.execute(
            "SELECT * FROM partner_commissions WHERE partner_code = ? AND period_key = ? LIMIT 1",
            (pcode, period_key),
        ).fetchone()
        if existing and existing["status"] == "PAID_OUT":
            results.append(
                {
                    "id": existing["id"],
                    "partner_code": pcode,
                    "period_key": period_key,
                    "tier": info["tier"],
                    "net_cash_collected_cents": int(existing["net_cash_collected_cents"]),
                    "commission_cents": int(existing["commission_cents"]),
                    "status": "PAID_OUT",
                }
            )
            continue

        # 仅统计渠道绑定生效后产生的当期账单实收现金，减去当期发生的已绑客户历史账单现金退款
        pay_row = conn.execute(
            """
            SELECT COALESCE(SUM(p.cash_paid_cents), 0) AS cash_in
            FROM invoice_payments p
            JOIN invoices i ON i.id = p.invoice_id
            JOIN partner_referrals r ON r.tenant_id = p.tenant_id
            WHERE r.partner_code = ?
              AND i.period_key = ?
              AND i.status != 'VOID'
              AND i.created_at >= r.bound_at
              AND p.created_at >= r.bound_at
            """,
            (pcode, period_key),
        ).fetchone()
        ref_row = conn.execute(
            """
            SELECT COALESCE(SUM(l.cash_delta_cents), 0) AS cash_refund
            FROM wallet_ledger l
            JOIN invoices i ON i.id = l.ref_id
            JOIN partner_referrals r ON r.tenant_id = l.tenant_id
            WHERE r.partner_code = ?
              AND l.entry_type = 'REFUND'
              AND substr(l.created_at, 1, 7) = ?
              AND i.created_at >= r.bound_at
              AND l.created_at >= r.bound_at
            """,
            (pcode, period_key),
        ).fetchone()

        net_cash = int(pay_row["cash_in"] or 0) - int(ref_row["cash_refund"] or 0)
        tier_eval = evaluate_partner_dynamic_tier_from_db(conn, pcode, period_key, base_tier=info["tier"])
        eff_tier = tier_eval["effective_tier"]
        tier_cfg = PARTNER_TIERS.get(eff_tier, PARTNER_TIERS["SILVER"])
        comm_cents = _signed_apply_bps(net_cash, int(tier_cfg["rate_bps"]))
        comm_id = f"pc_{period_key.replace('-', '')}_{pcode}"

        conn.execute(
            """
            INSERT INTO partner_commissions (id, partner_code, period_key, net_cash_collected_cents, commission_cents, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'CALCULATED', ?)
            ON CONFLICT(partner_code, period_key) DO UPDATE SET
                net_cash_collected_cents = excluded.net_cash_collected_cents,
                commission_cents = excluded.commission_cents,
                status = 'CALCULATED',
                created_at = excluded.created_at
            WHERE partner_commissions.status != 'PAID_OUT'
            """,
            (comm_id, pcode, period_key, net_cash, comm_cents, now),
        )
        results.append(
            {
                "id": comm_id,
                "partner_code": pcode,
                "period_key": period_key,
                "tier": eff_tier,
                "net_cash_collected_cents": net_cash,
                "commission_cents": comm_cents,
                "status": "CALCULATED",
            }
        )
    return results
