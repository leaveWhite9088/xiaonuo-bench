# -*- coding: utf-8 -*-
"""多格式财务报表导出服务：支持 CSV 应收台账、金蝶 XML 凭证桥接与传统制造业 ASCII 对账单。"""
import sqlite3
from typing import Any, Dict

from app.domain.reconcile import build_reconciliation_report
from app.legacy_v1.v1_ar_aging_matrix import generate_v1_ar_aging_report
from app.legacy_v1.v1_statement_ascii import render_tenant_ascii_statement_v1
from app.legacy_v1.v1_xml_kingdee_exporter import export_period_kingdee_xml_v1
from app.utils.csv_parser import format_records_to_csv


def export_ar_aging_csv(conn: sqlite3.Connection, as_of_iso: str = "2026-11-14T00:00:00Z") -> str:
    rep = generate_v1_ar_aging_report(conn, as_of_iso=as_of_iso)
    cols = ["invoice_id", "tenant_id", "company_name", "age_days", "bucket", "outstanding_cents", "provision_cents"]
    return format_records_to_csv(rep["items"], cols)


def export_kingdee_voucher_xml(conn: sqlite3.Connection, period_key: str) -> str:
    return export_period_kingdee_xml_v1(conn, period_key=period_key)


def export_tenant_legacy_statement_txt(conn: sqlite3.Connection, tenant_id: str, period_key: str) -> str:
    return render_tenant_ascii_statement_v1(conn, tenant_id=tenant_id, period_key=period_key)


def build_executive_close_pack(conn: sqlite3.Connection, period_key: str) -> Dict[str, Any]:
    rec = build_reconciliation_report(conn, period_key)
    aging = generate_v1_ar_aging_report(conn)
    return {
        "reconciliation": rec,
        "ar_aging_summary": {
            "total_outstanding_cents": aging["total_outstanding_cents"],
            "total_bad_debt_provision_cents": aging["total_bad_debt_provision_cents"],
            "buckets_cents": aging["buckets_cents"],
        },
    }


from app.legacy_ops_2024.legacy_gl_voucher_printer import format_u8_voucher_batch_text
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.v2_legacy_adapters.erp_csv_bridge_2025 import export_invoices_for_target_erp


def export_period_u8_vouchers_text(conn, period_key: str) -> str:
    generate_gl_entries_for_period(conn, period_key)
    rows = conn.execute("SELECT * FROM gl_journal_entries WHERE period_key = ? ORDER BY id ASC", (period_key,)).fetchall()
    mapped = [
        {
            "account_code": r["debit_account"] or r["credit_account"],
            "debit_cents": int(r["debit_cents"] or 0),
            "credit_cents": int(r["credit_cents"] or 0),
            "memo": r["ref_id"],
        }
        for r in rows
    ]
    return format_u8_voucher_batch_text(period_key, mapped)


def export_period_erp_dialect_csv(conn, period_key: str, erp_dialect: str = "KINGDEE_CLOUD") -> str:
    rows = conn.execute("SELECT * FROM invoices WHERE period_key = ? ORDER BY id ASC", (period_key,)).fetchall()
    return export_invoices_for_target_erp([dict(r) for r in rows], erp_dialect=erp_dialect)


def export_paginated_invoices_csv(
    conn: sqlite3.Connection,
    period_key: str,
    page: int = 1,
    page_size: int = 20,
) -> str:
    """分页导出指定账期应收账单 CSV 明细。"""
    p = max(1, int(page))
    sz = max(1, min(200, int(page_size)))
    offset = (p - 1) * sz
    # 按账单创建时间倒序及主键升序稳定排序分页拉取导出行
    rows = conn.execute(
        """
        SELECT i.id AS invoice_id, i.tenant_id, t.company_name, i.period_key,
               i.plan_code, i.total_cents, i.paid_cents, i.status, i.dispute_reason, i.created_at
        FROM invoices i
        JOIN tenants t ON t.id = i.tenant_id
        WHERE i.period_key = ?
        ORDER BY i.created_at DESC, i.id ASC
        LIMIT ? OFFSET ?
        """,
        (period_key, sz, offset),
    ).fetchall()
    cols = [
        "invoice_id",
        "tenant_id",
        "company_name",
        "period_key",
        "plan_code",
        "total_cents",
        "paid_cents",
        "status",
        "dispute_reason",
        "created_at",
    ]
    return format_records_to_csv([dict(r) for r in rows], cols)


def run_standalone_period_audit_snapshot(db_path: str, period_key: str) -> Dict[str, Any]:
    """独立打开只读连接拉取账期审计快照（确保异常路径也能关闭数据库连接）。"""
    raw_conn = sqlite3.connect(db_path, timeout=5.0)
    try:
        raw_conn.row_factory = sqlite3.Row
        if (
            not period_key
            or len(period_key) != 7
            or period_key[4] != "-"
            or not period_key[:4].isdigit()
            or not period_key[5:].isdigit()
            or not (1 <= int(period_key[5:]) <= 12)
        ):
            raise ValueError(f"非法账期格式: {period_key}")
        cnt = raw_conn.execute("SELECT COUNT(*) AS c FROM invoices WHERE period_key = ?", (period_key,)).fetchone()["c"]
        return {"period_key": period_key, "invoice_count": int(cnt)}
    finally:
        raw_conn.close()
