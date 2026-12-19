# -*- coding: utf-8 -*-
"""金税四期数电发票（增值税专用发票 / 普通发票 / 红字信息表冲销）编排服务。"""
from datetime import datetime, timezone
import math
import sqlite3
import uuid
from typing import Any, Dict, List

from app.infra.config import FAPIAO_SINGLE_SHEET_MAX_CENTS, FEATURE_FLAGS, TAX_PROFILES
from app.infra.db import parse_legacy_amount_cents
from app.repos.billing_repo import get_invoice
from app.repos.fapiao_repo import (
    find_active_fapiao_for_invoice,
    get_fapiao_by_id,
    insert_fapiao_request,
    list_tenant_fapiaos,
)
from app.repos.tenant_repo import get_tenant_by_id
from app.vendor_blackbox.chinatax_golden4_sdk import query_tax_bureau_issued_page
from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_exact


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def request_vat_fapiao_for_invoice(
    conn: sqlite3.Connection,
    tenant_id: str,
    invoice_id: str,
    buyer_tax_id: str,
    fapiao_type: str = "VAT_SPECIAL_E",
) -> Dict[str, Any]:
    """针对已实付账单申请开具数电增值税发票（自动扣除赠送金抵扣额，仅对现金实付含税额开票）。"""
    tax_no = (buyer_tax_id or "").strip().upper()
    if len(tax_no) < 15 or len(tax_no) > 20:
        raise ValueError("纳税人识别号（统一社会信用代码）长度须为 15~20 位")

    tenant = get_tenant_by_id(conn, tenant_id)
    if not tenant:
        raise LookupError("租户不存在")

    tax_profile = TAX_PROFILES.get(tenant.get("tax_profile_code", "CN_VAT_6_INCLUSIVE"), TAX_PROFILES["CN_VAT_6_INCLUSIVE"])
    if not tax_profile.get("fapiao_eligible", True):
        raise ValueError(f"当前税务档案 {tax_profile['code']} 属于境外税制，不支持开具中国增值税发票")

    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise LookupError("账单不存在")
    if inv["tenant_id"] != tenant_id:
        raise PermissionError("无权为其他租户账单申请开票")
    if inv["status"] != "PAID":
        raise ValueError("仅已结清（PAID）状态的账单支持申请开票")

    existing = find_active_fapiao_for_invoice(conn, invoice_id)
    if existing:
        return existing

    # 依据税法合规要求：运营赠送金视同商业折扣，仅按实际现金支付净额（已扣现金退款）开票
    pay_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(cash_paid_cents), 0) AS cash_paid FROM invoice_payments WHERE invoice_id = ?",
        (invoice_id,),
    ).fetchone()
    cash_paid = int(pay_row["cash_paid"] or 0) if (pay_row and int(pay_row["cnt"]) > 0) else parse_legacy_amount_cents(dict(inv), "paid_cents")
    ref_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(cash_delta_cents), 0) AS cash_ref FROM wallet_ledger WHERE entry_type = 'REFUND' AND ref_id = ?",
        (invoice_id,),
    ).fetchone()
    cash_refunded = max(0, int(ref_row["cash_ref"] or 0)) if (ref_row and int(ref_row["cnt"]) > 0) else int(inv["refunded_cents"] or 0)
    net_cash_invoiceable = max(0, cash_paid - cash_refunded)
    if net_cash_invoiceable <= 0:
        raise ValueError("该账单全部由赠送金抵扣或已全额退费，可开票现金实付金额为 0")

    rate_bps = int(tax_profile["rate_bps"])
    if rate_bps > 0:
        net_cents, tax_cents = split_inclusive_vat_exact(net_cash_invoiceable, rate_bps)
    else:
        net_cents = net_cash_invoiceable
        tax_cents = 0

    sheet_count = 1
    if FEATURE_FLAGS.get("FAPIAO_AUTO_SPLIT_SHEET", True) and net_cash_invoiceable > FAPIAO_SINGLE_SHEET_MAX_CENTS:
        sheet_count = int(math.ceil(net_cash_invoiceable / float(FAPIAO_SINGLE_SHEET_MAX_CENTS)))

    fp_id = f"FP-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:6].upper()}"
    now = _now_iso()
    record = {
        "id": fp_id,
        "tenant_id": tenant_id,
        "invoice_id": invoice_id,
        "fapiao_type": fapiao_type,
        "buyer_tax_id": tax_no,
        "title": tenant["company_name"],
        "net_amount_cents": net_cents,
        "tax_amount_cents": tax_cents,
        "gross_amount_cents": net_cash_invoiceable,
        "sheet_count": sheet_count,
        "status": "ISSUED",
        "red_letter_of": None,
        "created_at": now,
    }
    insert_fapiao_request(conn, record)
    return record


def issue_red_letter_fapiao(conn: sqlite3.Connection, original_fapiao_id: str, operator: str = "finance_admin") -> Dict[str, Any]:
    """对已开具的蓝字发票执行全额红字信息表冲红。"""
    orig = get_fapiao_by_id(conn, original_fapiao_id)
    if not orig:
        raise LookupError("原蓝字发票记录不存在")
    if orig["status"] in ("RED_REVERSED", "RED_ISSUED", "VOID"):
        raise ValueError(f"当前发票状态不支持红字冲销: {orig['status']}")

    now = _now_iso()
    red_id = f"FP-RED-{uuid.uuid4().hex[:6].upper()}"
    red_record = {
        "id": red_id,
        "tenant_id": orig["tenant_id"],
        "invoice_id": orig["invoice_id"],
        "fapiao_type": orig["fapiao_type"],
        "buyer_tax_id": orig["buyer_tax_id"],
        "title": orig["title"],
        "net_amount_cents": -abs(int(orig["net_amount_cents"])),
        "tax_amount_cents": -abs(int(orig["tax_amount_cents"])),
        "gross_amount_cents": -abs(int(orig["gross_amount_cents"])),
        "sheet_count": 1,
        "status": "RED_ISSUED",
        "red_letter_of": original_fapiao_id,
        "created_at": now,
    }
    insert_fapiao_request(conn, red_record)
    conn.execute("UPDATE fapiao_requests SET status = 'RED_REVERSED' WHERE id = ?", (original_fapiao_id,))
    conn.execute(
        "INSERT INTO audit_logs (actor, action, target_id, detail, created_at) VALUES (?, 'RED_FAPIAO', ?, ?, ?)",
        (operator, original_fapiao_id, f"red_id={red_id}", now),
    )
    return red_record


def get_tenant_fapiao_list(conn: sqlite3.Connection, tenant_id: str) -> List[Dict[str, Any]]:
    return list_tenant_fapiaos(conn, tenant_id)


def preview_invoice_fapiao_split(
    conn: sqlite3.Connection,
    tenant_id: str,
    invoice_id: str,
) -> Dict[str, Any]:
    """预览账单可开具数电票的子票拆分明细与价税合计。"""
    tenant = get_tenant_by_id(conn, tenant_id)
    if not tenant:
        raise LookupError("租户不存在")
    inv = get_invoice(conn, invoice_id)
    if not inv:
        raise LookupError("账单不存在")
    if inv["tenant_id"] != tenant_id:
        raise PermissionError("无权预览其他租户的开票拆分")

    tax_profile = TAX_PROFILES.get(tenant.get("tax_profile_code", "CN_VAT_6_INCLUSIVE"), TAX_PROFILES["CN_VAT_6_INCLUSIVE"])
    rate_bps = int(tax_profile["rate_bps"])
    # 仅按现金实付净额（已扣赠送金与现金退款）生成拆票预览明细，确保分角守恒
    pay_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(cash_paid_cents), 0) AS cash_paid FROM invoice_payments WHERE invoice_id = ?",
        (invoice_id,),
    ).fetchone()
    cash_paid = int(pay_row["cash_paid"] or 0) if (pay_row and int(pay_row["cnt"]) > 0) else parse_legacy_amount_cents(dict(inv), "paid_cents")
    ref_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(cash_delta_cents), 0) AS cash_ref FROM wallet_ledger WHERE entry_type = 'REFUND' AND ref_id = ?",
        (invoice_id,),
    ).fetchone()
    cash_refunded = max(0, int(ref_row["cash_ref"] or 0)) if (ref_row and int(ref_row["cnt"]) > 0) else int(inv["refunded_cents"] or 0)
    gross = max(0, cash_paid - cash_refunded)
    total_net, total_tax = split_inclusive_vat_exact(gross, rate_bps) if gross > 0 else (0, 0)
    limit = max(10_000, int(FAPIAO_SINGLE_SHEET_MAX_CENTS))
    sheet_cnt = max(1, int(math.ceil(gross / float(limit)))) if gross > 0 else 0
    sheets: List[Dict[str, Any]] = []
    rem = gross
    alloc_net = 0
    alloc_tax = 0
    for idx in range(1, sheet_cnt + 1):
        if idx < sheet_cnt:
            sh_gross = min(limit, rem)
            sh_net, sh_tax = split_inclusive_vat_exact(sh_gross, rate_bps)
            alloc_net += sh_net
            alloc_tax += sh_tax
            rem -= sh_gross
        else:
            sh_gross = rem
            sh_net = total_net - alloc_net
            sh_tax = total_tax - alloc_tax
            rem = 0
        sheets.append({
            "sheet_seq": idx,
            "net_cents": sh_net,
            "tax_cents": sh_tax,
            "gross_cents": sh_gross,
        })
    return {
        "invoice_id": invoice_id,
        "sheet_count": len(sheets),
        "single_sheet_ceiling_cents": limit,
        "total_net_cents": total_net,
        "total_tax_cents": total_tax,
        "total_gross_cents": gross,
        "penny_conserved": (
            sum(s["net_cents"] for s in sheets) == total_net
            and sum(s["tax_cents"] for s in sheets) == total_tax
            and sum(s["gross_cents"] for s in sheets) == gross
        ),
        "sheets": sheets,
    }


def reconcile_period_fapiao_ledger(conn: sqlite3.Connection, period_key: str) -> Dict[str, Any]:
    """拉取指定账期税局底账（循环翻页直至拉齐）并汇总有效蓝票（ISSUED）开票总金额。"""
    cursor = 0
    seen_ids = set()
    records: List[Dict[str, Any]] = []
    while True:
        resp = query_tax_bureau_issued_page(conn, period_key=period_key, cursor=cursor, page_size=50)
        for r in resp["records"]:
            rid = r["id"]
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            if r["status"] == "ISSUED":
                records.append(r)
        if not resp.get("has_more"):
            break
        nxt = resp.get("next_cursor")
        if nxt is None or int(nxt) <= cursor:
            break
        cursor = int(nxt)
    gross_sum = sum(int(r["gross_amount_cents"]) for r in records)
    tax_sum = sum(int(r["tax_amount_cents"]) for r in records)
    return {
        "period_key": period_key,
        "fetched_count": len(records),
        "gross_total_cents": gross_sum,
        "tax_total_cents": tax_sum,
    }
