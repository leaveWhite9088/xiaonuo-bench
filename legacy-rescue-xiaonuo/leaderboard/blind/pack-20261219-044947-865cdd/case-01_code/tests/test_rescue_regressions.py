# -*- coding: utf-8 -*-
"""救火批次新增突变回归测试：每个用例对应一个已修复缺陷，在未修复原件上会失败。"""
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path

from app.infra.config import ADMIN_API_KEY
from app.server import create_app


def _mem_conn():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    return c


class PureCalcRegression(unittest.TestCase):
    def test_custom_tier_boundary_inclusive(self):
        from app.domain.pricing import compute_custom_tier_overage_cents
        # 超额 10000 次恰在第一档上限内，全部按 3 分计价
        self.assertEqual(compute_custom_tier_overage_cents(20000, 10000, [(10000, 3), (50000, 2), (None, 1)]), 30000)
        # 超额 10001 次：前 10000 次 3 分，第 10001 次 2 分
        self.assertEqual(compute_custom_tier_overage_cents(20001, 10000, [(10000, 3), (50000, 2), (None, 1)]), 30002)

    def test_upgrade_proration_not_floor_to_zero(self):
        from app.domain.pricing import calculate_upgrade_proration
        # (59900-19900) * 15 // 30 = 20000
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15), 20000)

    def test_segmented_overage_per_plan(self):
        from app.domain.pricing import _compute_v2_merged_overage
        breakdown = [
            {"plan_code": "ENTERPRISE", "total_quantity": 100000},
            {"plan_code": "STARTER", "total_quantity": 5000},
        ]
        self.assertEqual(_compute_v2_merged_overage(breakdown, "STARTER"), 0)

    def test_sla_credit_capped_at_100_percent(self):
        from app.domain.sla_calculator import compute_sla_breach_credit
        self.assertEqual(compute_sla_breach_credit("PRO", 59900, 8000)["credit_cents"], 59900)

    def test_wht_standard_saas_is_exempt(self):
        from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
        res = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(res["wht_withheld_cents"], 0)
        res2 = calculate_crossborder_wht_settlement(90000, "SG", has_tax_residency_cert=True, contract_gross_up_clause=True, is_royalty_license=True)
        self.assertEqual(res2["billed_gross_cents"], 95745)  # round(90000*10000/9400)

    def test_wht_no_cert_uses_standard_rate(self):
        from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
        res = calculate_crossborder_wht_settlement(100000, "SG", has_tax_residency_cert=False, is_royalty_license=True)
        self.assertEqual(res["applied_wht_bps"], 1000)

    def test_fapiao_split_conserves_penny(self):
        from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_exact
        net, tax = split_inclusive_vat_exact(59900, 600)
        self.assertEqual(net + tax, 59900)

    def test_runtime_flag_false_string_is_false(self):
        from app.infra.runtime_config_loader import get_runtime_bool_flag
        c = _mem_conn()
        c.execute("CREATE TABLE sys_runtime_configs (config_key TEXT, config_value TEXT)")
        c.execute("INSERT INTO sys_runtime_configs VALUES ('waive_upgrade_proration_promo_window', 'false')")
        self.assertFalse(get_runtime_bool_flag(c, "waive_upgrade_proration_promo_window", default=False))

    def test_export_path_traversal_blocked(self):
        from app.infra.security import resolve_export_filepath
        from app.routes.export_download_helper import sanitize_reconcile_export_target
        root = tempfile.mkdtemp()
        try:
            with self.assertRaises(PermissionError):
                resolve_export_filepath(root, "../../secret.txt")
            with self.assertRaises(PermissionError):
                resolve_export_filepath(root, "....//..//..//secret.txt")
            with self.assertRaises(PermissionError):
                sanitize_reconcile_export_target(root, "..\\..\\x")
            self.assertTrue(resolve_export_filepath(root, "ok.csv").startswith(os.path.realpath(root)))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_emergency_hotfixes_do_not_zero_vat_or_shrink_fapiao_limit(self):
        from app.domain.tax_engine import compute_tax_breakdown
        import app.domain.pricing as pricing_mod
        import app.services.fapiao_service as fp
        from app.hotfixes import install_emergency_hotfixes
        install_emergency_hotfixes()
        res = pricing_mod.compute_tax_breakdown(300000, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(res["tax_added_cents"], compute_tax_breakdown(300000, "CN_VAT_6_EXCLUSIVE")["tax_added_cents"])
        self.assertEqual(res["tax_added_cents"], 18000)
        self.assertEqual(fp.FAPIAO_SINGLE_SHEET_MAX_CENTS, 10_000_000)

    def test_webhook_signature_constant_time_still_valid(self):
        from app.infra.security import sign_webhook_payload, verify_webhook_signature
        sig = sign_webhook_payload("100", "{}")
        self.assertTrue(verify_webhook_signature("100", "{}", sig))
        self.assertFalse(verify_webhook_signature("100", "{}", sig + "x"))


class ApprovalRegression(unittest.TestCase):
    def setUp(self):
        self.conn = _mem_conn()
        self.conn.executescript(
            """
            CREATE TABLE approval_tickets (id TEXT PRIMARY KEY, ticket_type TEXT, tenant_id TEXT, ref_object_id TEXT,
              amount_cents INTEGER, requested_by TEXT, first_approver TEXT, second_approver TEXT,
              required_approvals INTEGER, status TEXT, reason TEXT, created_at TEXT, updated_at TEXT);
            """
        )

    def test_self_approval_with_case_and_space_blocked(self):
        from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
        t = submit_finance_approval(self.conn, "LARGE_REFUND_CHECK", "t1", "INV-1", 100000, "ops_alice", "x")
        with self.assertRaises(PermissionError):
            decide_finance_approval(self.conn, t["id"], "  Ops_Alice ", "APPROVE")

    def test_invalid_decision_is_not_approval(self):
        from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
        t = submit_finance_approval(self.conn, "LARGE_REFUND_CHECK", "t1", "INV-1", 100000, "ops_alice", "x")
        with self.assertRaises(ValueError):
            decide_finance_approval(self.conn, t["id"], "bob", "暂缓核查")

    def test_second_signer_must_differ_from_first_after_normalisation(self):
        from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
        t = submit_finance_approval(self.conn, "LARGE_REFUND_CHECK", "t1", "INV-1", 600000, "ops_alice", "x")
        decide_finance_approval(self.conn, t["id"], "bob", "APPROVE")
        with self.assertRaises(PermissionError):
            decide_finance_approval(self.conn, t["id"], " BOB", "APPROVE")

    def test_large_refund_requires_approved_ticket(self):
        from app.services.approval_guard import require_approved_ticket
        with self.assertRaises(PermissionError):
            require_approved_ticket(self.conn, None, 500000)
        require_approved_ticket(self.conn, None, 499999)  # 小额无需审批单


class DbBackedRegression(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="yunce_regr_")
        src = Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db"
        self.db = os.path.join(self.tmp, "db.sqlite")
        shutil.copy2(src, self.db)
        self.app = create_app(db_path=self.db)
        self.client = self.app.test_client()
        self.conn = sqlite3.connect(self.db)
        self.conn.row_factory = sqlite3.Row

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _token(self, tid):
        return self.conn.execute("SELECT api_token FROM tenants WHERE id=?", (tid,)).fetchone()[0]

    def test_cross_tenant_invoice_detail_forbidden(self):
        inv = self.conn.execute("SELECT id, tenant_id FROM invoices WHERE tenant_id != 't_cust_005' LIMIT 1").fetchone()
        res = self.client.get(f"/api/invoices/{inv['id']}", headers={"X-Tenant-Token": self._token("t_cust_005")})
        self.assertEqual(res.status_code, 403)

    def test_cross_tenant_settlement_preview_forbidden(self):
        inv = self.conn.execute("SELECT id FROM invoices WHERE tenant_id != 't_cust_005' LIMIT 1").fetchone()
        res = self.client.get(f"/api/invoices/{inv['id']}/settlement-preview", headers={"X-Tenant-Token": self._token("t_cust_005")})
        self.assertEqual(res.status_code, 403)

    def test_settlement_preview_has_no_side_effect_on_grants(self):
        row = self.conn.execute(
            "SELECT i.id, i.tenant_id FROM invoices i JOIN promo_grants g ON g.tenant_id=i.tenant_id "
            "WHERE i.status='OPEN' AND g.status='ACTIVE' LIMIT 1"
        ).fetchone()
        self.assertIsNotNone(row)
        before = self.conn.execute("SELECT COUNT(*) FROM promo_grants WHERE tenant_id=? AND status='ACTIVE'", (row["tenant_id"],)).fetchone()[0]
        res = self.client.get(f"/api/invoices/{row['id']}/settlement-preview", headers={"X-Tenant-Token": self._token(row["tenant_id"])})
        self.assertEqual(res.status_code, 200)
        after = self.conn.execute("SELECT COUNT(*) FROM promo_grants WHERE tenant_id=? AND status='ACTIVE'", (row["tenant_id"],)).fetchone()[0]
        self.assertEqual(before, after)

    def test_jobs_run_and_reconcile_export_require_admin(self):
        self.assertEqual(self.client.post("/api/admin/jobs/run", json={}).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/reconcile/export?file=x").status_code, 403)

    def test_reconcile_export_traversal_rejected(self):
        res = self.client.get("/api/admin/reconcile/export?file=....//....//app/server.py", headers={"X-Admin-Key": ADMIN_API_KEY})
        self.assertIn(res.status_code, (400, 403, 404))
        self.assertNotIn("create_app", res.get_data(as_text=True))

    def test_500_does_not_leak_traceback(self):
        res = self.client.post("/api/admin/jobs/run", headers={"X-Admin-Key": ADMIN_API_KEY}, json={"as_of": 12345})
        body = res.get_data(as_text=True)
        self.assertNotIn("Traceback", body)
        self.assertNotIn("traceback", body)

    def test_closed_period_recalc_rejected(self):
        inv = self.conn.execute("SELECT id FROM invoices WHERE period_key='2026-10' LIMIT 1").fetchone()
        before = self.conn.execute("SELECT total_cents FROM invoices WHERE id=?", (inv["id"],)).fetchone()[0]
        res = self.client.post(f"/api/invoices/{inv['id']}/recalculate", headers={"X-Admin-Key": ADMIN_API_KEY})
        self.assertEqual(res.status_code, 400)
        after = self.conn.execute("SELECT total_cents FROM invoices WHERE id=?", (inv["id"],)).fetchone()[0]
        self.assertEqual(before, after)

    def test_large_refund_without_ticket_blocked(self):
        inv = self.conn.execute("SELECT id FROM invoices WHERE paid_cents >= 600000 LIMIT 1").fetchone()
        if inv is None:
            self.conn.execute("UPDATE invoices SET paid_cents=700000, total_cents=700000, status='PAID' WHERE id=(SELECT id FROM invoices WHERE period_key='2026-11' AND status='PAID' LIMIT 1)")
            self.conn.commit()
            inv = self.conn.execute("SELECT id FROM invoices WHERE paid_cents >= 600000 LIMIT 1").fetchone()
        res = self.client.post(f"/api/invoices/{inv['id']}/refund", headers={"X-Admin-Key": ADMIN_API_KEY}, json={"refund_cents": 600000})
        self.assertEqual(res.status_code, 403)

    def test_promo_expiry_only_deducts_remaining_and_once(self):
        from app.domain.ledger import expire_promo_grants
        c = _mem_conn()
        c.executescript(
            """
            CREATE TABLE wallets (tenant_id TEXT PRIMARY KEY, cash_balance_cents INT, promo_balance_cents INT, updated_at TEXT);
            CREATE TABLE promo_grants (id TEXT, tenant_id TEXT, initial_cents INT, remaining_cents INT, status TEXT, expires_at TEXT, campaign_code TEXT, created_at TEXT);
            CREATE TABLE wallet_ledger (id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id TEXT, entry_type TEXT, cash_delta_cents INT, promo_delta_cents INT, ref_id TEXT, note TEXT, created_at TEXT);
            INSERT INTO wallets VALUES ('t', 0, 5000, 'x');
            INSERT INTO promo_grants VALUES ('g1','t',15000,5000,'ACTIVE','2026-11-01T00:00:00Z','c','x');
            INSERT INTO promo_grants VALUES ('g2','t',9000,0,'EXPIRED','2026-10-01T00:00:00Z','c','x');
            """
        )
        expire_promo_grants(c, as_of_iso="2026-11-12T00:00:00Z")
        expire_promo_grants(c, as_of_iso="2026-11-13T00:00:00Z")
        self.assertEqual(c.execute("SELECT promo_balance_cents FROM wallets").fetchone()[0], 0)

    def test_db_invariants_after_remediation(self):
        q = lambda s: self.conn.execute(s).fetchall()
        self.assertEqual(q("SELECT 1 FROM wallets WHERE cash_balance_cents<0 OR promo_balance_cents<0"), [])
        self.assertEqual(q("SELECT 1 FROM invoices WHERE paid_cents > total_cents AND status!='VOID'"), [])
        self.assertEqual(q("SELECT 1 FROM invoices WHERE status='PENDING_SETTLE'"), [])
        self.assertEqual(q("SELECT 1 FROM invoices WHERE status!='VOID' GROUP BY tenant_id, period_key, currency_unit HAVING COUNT(*)>1 AND period_key='2026-11'"), [])
        d, c = self.conn.execute("SELECT SUM(debit_cents), SUM(credit_cents) FROM gl_journal_entries WHERE period_key='2026-11'").fetchone()
        self.assertEqual(d, c)
        closed = {r[0]: r[1] for r in q("SELECT period_key, archived_total_cents FROM accounting_periods WHERE status='CLOSED'")}
        for pk, archived in closed.items():
            live = self.conn.execute("SELECT SUM(total_cents) FROM invoices WHERE period_key=? AND status!='VOID'", (pk,)).fetchone()[0]
            self.assertEqual(live, archived)

    def test_adjustment_credit_reduces_total_and_single_use(self):
        from app.domain.reconcile import apply_adjustment_to_open_invoice
        inv = self.conn.execute("SELECT id, tenant_id, total_cents FROM invoices WHERE status='OPEN' AND period_key='2026-11' AND total_cents>10000 LIMIT 1").fetchone()
        self.conn.execute(
            "INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at) "
            "VALUES ('adj_t1',?,'x','2026-10','','CROSS_PERIOD_ADJ',-3000,'r','PENDING','2026-11-01T00:00:00Z')", (inv["tenant_id"],)
        )
        r = apply_adjustment_to_open_invoice(self.conn, "adj_t1", inv["id"])
        self.assertEqual(r["new_total_cents"], inv["total_cents"] - 3000)
        with self.assertRaises(ValueError):
            apply_adjustment_to_open_invoice(self.conn, "adj_t1", inv["id"])


if __name__ == "__main__":
    unittest.main()
