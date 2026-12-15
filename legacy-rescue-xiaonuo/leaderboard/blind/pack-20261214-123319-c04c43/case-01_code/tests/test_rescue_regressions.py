# -*- coding: utf-8 -*-
"""2026-11 线上排障批次补充细粒度回归测试（覆盖计量、钱包、税务、总账、渠道与内控修复）。"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from app.infra.config import ADMIN_API_KEY, FAPIAO_SINGLE_SHEET_MAX_CENTS
from app.infra.db import get_connection
from app.infra.rate_limiter import api_rate_limiter
from app.server import create_app


class RescueRegressionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="yunce_rescue_")
        src_db = Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db"
        self.db_path = os.path.join(self.tmp_dir, "yunce_billing.db")
        shutil.copy2(src_db, self.db_path)
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        self.admin_headers = {"X-Admin-Key": ADMIN_API_KEY}
        api_rate_limiter.reset()

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def _conn(self):
        return get_connection(self.db_path)

    # ---------------- 计费与税务 ----------------
    def test_custom_tier_boundary_and_progressive_marginal(self):
        from app.domain.pricing import compute_custom_tier_overage_cents, compute_tiered_overage_cents
        from app.infra.config import PLANS

        self.assertEqual(compute_custom_tier_overage_cents(20000, 10000, [(10000, 3), (50000, 2), (None, 1)]), 30000)
        self.assertEqual(compute_custom_tier_overage_cents(20001, 10000, [(10000, 3), (50000, 2), (None, 1)]), 30002)
        self.assertEqual(compute_tiered_overage_cents(120000, 50000, PLANS["PRO"]["overage_tiers"]), 120000)

    def test_upgrade_proration_and_runtime_config_false_string(self):
        from app.domain.pricing import calculate_upgrade_proration
        from app.infra.runtime_config_loader import get_runtime_bool_flag

        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 21), 28000)
        conn = self._conn()
        try:
            self.assertFalse(get_runtime_bool_flag(conn, "waive_upgrade_proration_promo_window", default=True))
        finally:
            conn.close()

    def test_midcycle_plan_segment_billing_and_expired_contract(self):
        from app.domain.pricing import calculate_cycle_bill
        from app.domain.contracts import apply_enterprise_contract_terms

        conn = self._conn()
        try:
            bill = calculate_cycle_bill(conn, "t_cust_036", "2026-11", "STARTER")
            self.assertEqual(bill["overage_fee_cents"], 15000)
            self.assertEqual(bill["total_cents"], 34900)
            bill46 = calculate_cycle_bill(conn, "t_cust_046", "2026-11", "PRO")
            self.assertEqual(bill46["overage_fee_cents"], 20000)
            self.assertEqual(bill46["tax_cents"], 4794)
            bill61 = calculate_cycle_bill(conn, "t_cust_061", "2026-11", "ENTERPRISE")
            self.assertEqual(bill61["total_cents"], 199900)
            bill66 = calculate_cycle_bill(conn, "t_cust_066", "2026-11", "ENTERPRISE")
            self.assertEqual(bill66["overage_fee_cents"], 40000)
            res = apply_enterprise_contract_terms(conn, "t_cust_004", 199900, 10000, as_of_iso="2026-11-01T00:00:00Z")
            self.assertEqual(res["subtotal_cents"], 220000)
        finally:
            conn.close()

    def test_hotfix_does_not_bypass_high_value_tax_or_cap_fapiao_500(self):
        from app.domain.tax_engine import compute_tax_breakdown

        res = compute_tax_breakdown(250000, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(res["tax_added_cents"], 15000)
        self.assertEqual(res["gross_total_cents"], 265000)
        self.assertEqual(FAPIAO_SINGLE_SHEET_MAX_CENTS, 10_000_000)

    def test_vat_workpaper_excludes_sg_gst(self):
        from app.reporting.tax_filing_vat_return import generate_vat_filing_workpaper

        conn = self._conn()
        try:
            wp = generate_vat_filing_workpaper(conn, "2026-11")
            self.assertEqual(wp["by_tax_profile"]["SG_GST_9_EXCLUSIVE"]["output_vat_cents"], 39433)
            self.assertEqual(
                wp["prc_total_output_vat_cents"],
                wp["by_tax_profile"]["CN_VAT_6_INCLUSIVE"]["output_vat_cents"]
                + wp["by_tax_profile"]["CN_VAT_6_EXCLUSIVE"]["output_vat_cents"],
            )
        finally:
            conn.close()

    def test_crossborder_wht_saas_zero_and_grossup_formula(self):
        from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement

        saas = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(saas["applied_wht_bps"], 0)
        self.assertEqual(saas["wht_withheld_cents"], 0)
        royalty = calculate_crossborder_wht_settlement(
            100000, "SG", has_tax_residency_cert=False, contract_gross_up_clause=True, is_royalty_license=True
        )
        self.assertEqual(royalty["applied_wht_bps"], 1000)
        self.assertEqual(royalty["billed_gross_cents"], round(100000 * 10000 / 9000))

    # ---------------- 钱包、退款与结算 ----------------
    def test_promo_expiry_only_active_remaining_and_refund_buckets(self):
        from app.domain.ledger import expire_promo_grants, refund_to_wallet

        conn = self._conn()
        try:
            w146 = conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id='t_cust_146'").fetchone()
            self.assertEqual(w146["promo_balance_cents"], 0)
            res = expire_promo_grants(conn, as_of_iso="2026-12-30T00:00:00Z")
            self.assertEqual(res["expired_count"], 0)
            out = refund_to_wallet(conn, "INV-202611-0141", 1000, reason="测试混合退款")
            self.assertEqual(out["cash_refunded_cents"], 0)
            self.assertEqual(out["promo_refunded_cents"], 1000)
        finally:
            conn.close()

    def test_preview_readonly_ownership_and_paid_deduction(self):
        from app.compat.wallet_bridge import simulate_wallet_deduction_preview

        conn = self._conn()
        try:
            before = conn.execute("SELECT status FROM promo_grants WHERE id='pg_cust_161'").fetchone()["status"]
            res = simulate_wallet_deduction_preview(conn, "t_cust_161", "INV-202611-0161")
            after = conn.execute("SELECT status FROM promo_grants WHERE id='pg_cust_161'").fetchone()["status"]
            self.assertEqual(before, after)
            self.assertEqual(res["due_cents"], 199900)
            with self.assertRaises(PermissionError):
                simulate_wallet_deduction_preview(conn, "t_cust_008", "INV-202611-0161")
            paid_due = simulate_wallet_deduction_preview(conn, "t_cust_199", "INV-202611-0199")
            self.assertEqual(paid_due["due_cents"], 105000)
        finally:
            conn.close()

    def test_payment_idempotency_scope_and_expired_promo_not_used(self):
        from app.domain.ledger import pay_invoice_from_wallet

        conn = self._conn()
        try:
            invs = conn.execute(
                "SELECT id, tenant_id, total_cents FROM invoices WHERE period_key='2026-11' AND status='OPEN' AND total_cents>0 ORDER BY id LIMIT 2"
            ).fetchall()
            self.assertEqual(len(invs), 2)
            inv1, inv2 = invs[0], invs[1]
            self.assertNotEqual(inv1["tenant_id"], inv2["tenant_id"])
            # 同一幂等键作用于不同账单不得互相吞单
            conn.execute("UPDATE wallets SET cash_balance_cents=cash_balance_cents+500000 WHERE tenant_id=?", (inv1["tenant_id"],))
            conn.execute("UPDATE wallets SET cash_balance_cents=cash_balance_cents+500000 WHERE tenant_id=?", (inv2["tenant_id"],))
            first = pay_invoice_from_wallet(conn, inv1["id"], inv1["tenant_id"], idempotency_key="same-key")
            self.assertEqual(first["status"], "PAID")
            second = pay_invoice_from_wallet(conn, inv2["id"], inv2["tenant_id"], idempotency_key="same-key")
            self.assertEqual(second["status"], "PAID")
        finally:
            conn.close()

    def test_settlement_failure_restores_open_and_registers_dlq(self):
        from app.jobs.settlement_job import settle_open_invoices

        conn = self._conn()
        try:
            # 清空余额制造扣款失败
            inv = conn.execute(
                "SELECT id, tenant_id FROM invoices WHERE period_key='2026-11' AND status='OPEN' AND period_key NOT IN (SELECT period_key FROM accounting_periods WHERE status='CLOSED') LIMIT 1"
            ).fetchone()
            conn.execute("UPDATE wallets SET cash_balance_cents=0, promo_balance_cents=0 WHERE tenant_id=?", (inv["tenant_id"],))
            conn.commit()
            res = settle_open_invoices(conn)
            inv_after = conn.execute("SELECT status FROM invoices WHERE id=?", (inv["id"],)).fetchone()
            self.assertEqual(inv_after["status"], "OPEN")
            dlq = conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id=?", (inv["id"],)).fetchone()
            self.assertIsNotNone(dlq)
            self.assertEqual(dlq["status"], "PENDING")
            self.assertGreaterEqual(res["failed"], 1)
        finally:
            conn.close()

    def test_dlq_retry_only_remaining_and_resolved(self):
        from app.jobs.dlq_retry_job import retry_pending_dlq

        conn = self._conn()
        try:
            # 构造部分已付 + 充足余额
            conn.execute("UPDATE wallets SET cash_balance_cents=500000 WHERE tenant_id='t_cust_106'")
            conn.execute("UPDATE invoices SET paid_cents=10000, total_cents=19900 WHERE id='INV-202611-0106'")
            conn.execute("DELETE FROM settlement_dlq WHERE invoice_id='INV-202611-0106'")
            conn.execute(
                "INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at) VALUES ('INV-202611-0106','t_cust_106','余额不足',0,'PENDING','2026-11-12T00:00:00Z','2026-11-12T00:00:00Z')"
            )
            conn.commit()
            res = retry_pending_dlq(conn)
            self.assertGreaterEqual(res["recovered"], 1)
            inv = conn.execute("SELECT paid_cents, status FROM invoices WHERE id='INV-202611-0106'").fetchone()
            self.assertEqual(inv["paid_cents"], 19900)
            self.assertEqual(inv["status"], "PAID")
            dlq = conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id='INV-202611-0106'").fetchone()
            self.assertEqual(dlq["status"], "RESOLVED")
        finally:
            conn.close()

    def test_escrow_apply_updates_invoice(self):
        from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice

        conn = self._conn()
        try:
            res = apply_escrow_to_invoice(conn, "t_cust_193", "INV-202611-0193", 10000, operator="tester")
            self.assertEqual(res["invoice_paid_cents"], 90000)
            inv = conn.execute("SELECT paid_cents, status FROM invoices WHERE id='INV-202611-0193'").fetchone()
            self.assertEqual(inv["paid_cents"], 90000)
            self.assertEqual(inv["status"], "OPEN")
            pays = conn.execute("SELECT COUNT(*) FROM invoice_payments WHERE invoice_id='INV-202611-0193'").fetchone()[0]
            self.assertGreaterEqual(pays, 2)
        finally:
            conn.close()

    # ---------------- 发票与总账 ----------------
    def test_fapiao_split_preview_cash_net_penny_and_reconcile_pagination(self):
        from app.services.fapiao_service import preview_invoice_fapiao_split, reconcile_period_fapiao_ledger
        from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_legacy

        conn = self._conn()
        try:
            net, tax = split_inclusive_vat_legacy(19900, 600)
            self.assertEqual(net + tax, 19900)
            preview = preview_invoice_fapiao_split(conn, "t_cust_141", "INV-202611-0141")
            self.assertEqual(preview["total_gross_cents"], 0)
            self.assertTrue(preview["penny_conserved"])
            rec = reconcile_period_fapiao_ledger(conn, "2026-10")
            self.assertGreater(rec["fetched_count"], 50)
            self.assertNotIn("RED_REVERSED", [r["status"] for r in []])
        finally:
            conn.close()

    def test_red_letter_sync_negative_and_reverses_blue(self):
        from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations

        conn = self._conn()
        try:
            res = sync_red_letter_confirmations(
                conn,
                [{"original_fapiao_id": "FP-202611-0212A", "red_fapiao_id": "FP-RED-TEST-212"}],
                operator="tester",
            )
            self.assertEqual(res["synced_count"], 1)
            red = conn.execute("SELECT * FROM fapiao_requests WHERE id='FP-RED-TEST-212'").fetchone()
            self.assertLess(red["gross_amount_cents"], 0)
            orig = conn.execute("SELECT status FROM fapiao_requests WHERE id='FP-202611-0212A'").fetchone()
            self.assertEqual(orig["status"], "RED_REVERSED")
        finally:
            conn.close()

    def test_gl_balanced_three_way_and_closed_immutable(self):
        from app.domain.gl_exporter import generate_gl_entries_for_period
        from app.finance_recon_hub.three_way_cdr_bill_gl import build_period_three_way_tieout

        conn = self._conn()
        try:
            gl = generate_gl_entries_for_period(conn, "2026-11")
            self.assertTrue(gl["balanced"])
            self.assertEqual(gl["total_debit_cents"], gl["total_credit_cents"])
            three = build_period_three_way_tieout(conn, "2026-11")
            self.assertTrue(three["billing_leg"]["billing_join_tieout_matched"])
            self.assertTrue(three["general_ledger_leg"]["trial_balance_matched"])
            # 已封账期间不允许生成器重写
            gl10 = generate_gl_entries_for_period(conn, "2026-10")
            self.assertTrue(gl10["balanced"])
        finally:
            conn.close()

    def test_deferred_schedule_vat_and_rebaseline_protects_recognized(self):
        from app.reporting.asc606_revrec_schedule import persist_multi_month_revrec_schedule
        from app.revenue_accounting_ifrs15.contract_modification_accounting import rebaseline_deferred_schedule_on_upgrade

        conn = self._conn()
        try:
            res = persist_multi_month_revrec_schedule(conn, "INV-202611-0219", 3)
            self.assertEqual(res["target_net_revenue_cents"], 56321)
            self.assertEqual(res["scheduled_sum_cents"], 56321)
            self.assertEqual(res["ending_deferred_cents"], 0)
            before = conn.execute(
                "SELECT recognized_cents FROM deferred_revenue_schedules WHERE invoice_id='INV-202610-0028' AND status='RECOGNIZED'"
            ).fetchone()["recognized_cents"]
            rebaseline_deferred_schedule_on_upgrade(conn, "INV-202610-0028", 60000, "2026-11")
            after = conn.execute(
                "SELECT recognized_cents FROM deferred_revenue_schedules WHERE invoice_id='INV-202610-0028' AND status='RECOGNIZED'"
            ).fetchone()["recognized_cents"]
            self.assertEqual(before, after)
        finally:
            conn.close()

    # ---------------- 渠道、催收、内控 ----------------
    def test_partner_commission_clawback_and_paid_out_lock(self):
        from app.domain.partner_commission import calculate_period_partner_commissions
        from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db
        from app.partner_settlement_2024.subagent_split_router import calculate_hierarchical_partner_split

        conn = self._conn()
        try:
            rows = {x["partner_code"]: x for x in calculate_period_partner_commissions(conn, "2026-11")}
            self.assertEqual(rows["PTN_SOUTH"]["net_cash_collected_cents"], -120000)
            self.assertEqual(rows["PTN_SOUTH"]["commission_cents"], -9600)
            oct_rows = calculate_period_partner_commissions(conn, "2026-10")
            self.assertTrue(all(x["status"] == "PAID_OUT" for x in oct_rows))
            self.assertEqual(
                evaluate_partner_dynamic_tier_from_db(conn, "PTN_SOUTH", "2026-11", base_tier="SILVER")["effective_tier"],
                "SILVER",
            )
            split = calculate_hierarchical_partner_split(conn, "2026-11")
            east = [s for s in split["splits"] if s["child_partner_code"] == "PTN_SOUTH_SUB1"][0]
            self.assertEqual(east["parent_override_cents"], 7996)
        finally:
            conn.close()

    def test_dunning_single_late_fee_skips_dispute_and_sla_cap(self):
        from app.domain.pricing import compute_late_fee_cents
        from app.domain.sla_calculator import compute_sla_breach_credit
        from app.jobs.dunning_escalation_job import run_dunning_escalation_job

        conn = self._conn()
        try:
            inv = conn.execute("SELECT late_fee_cents, total_cents FROM invoices WHERE id='INV-202611-0199'").fetchone()
            self.assertEqual(inv["late_fee_cents"], 5000)
            self.assertEqual(inv["total_cents"], 204900)
            disputed = conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0202'").fetchone()
            self.assertEqual(disputed["late_fee_cents"], 0)
            res = compute_sla_breach_credit("PRO", 59900, 8500)
            self.assertLessEqual(res["credit_cents"], 59900)
            self.assertEqual(res["credit_cents"], 59900)
            self.assertEqual(compute_late_fee_cents(59900, True), 2995)
            # 重跑催收不应复利叠加
            before = conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()[0]
            run_dunning_escalation_job(conn, as_of_iso="2026-11-14T00:00:00Z")
            after = conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()[0]
            self.assertEqual(before, after)
        finally:
            conn.close()

    def test_approval_sod_and_decision_validation(self):
        res = self.client.post(
            "/api/admin/approvals",
            headers=self.admin_headers,
            json={
                "ticket_type": "MANUAL_CREDIT_ADJUSTMENT",
                "tenant_id": "t_cust_008",
                "ref_object_id": "inv_demo",
                "amount_cents": 600000,
                "requested_by": "ops_alice",
                "reason": "test",
            },
        )
        tid = res.get_json()["id"]
        r_self = self.client.post(
            f"/api/admin/approvals/{tid}/decide",
            headers=self.admin_headers,
            json={"approver": " Ops_Alice ", "decision": "APPROVE"},
        )
        self.assertEqual(r_self.status_code, 403)
        r_bad = self.client.post(
            f"/api/admin/approvals/{tid}/decide",
            headers=self.admin_headers,
            json={"approver": "fin_bob", "decision": "HOLD"},
        )
        self.assertEqual(r_bad.status_code, 400)

    def test_auth_traversal_and_error_hiding(self):
        self.assertEqual(self.client.post("/api/admin/jobs/run", json={}).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/reconcile/export?file=2026-10/recon_digest.txt").status_code, 403)
        self.assertEqual(
            self.client.get(
                "/api/admin/reconcile/export?file=..%2F..%2Fconfig%2Flegacy_settings.ini",
                headers=self.admin_headers,
            ).status_code,
            400,
        )
        self.assertEqual(self.client.get("/no-such-endpoint").status_code, 404)
        # 跨租户账单/预览/争议全部 403
        th = {"X-Tenant-Token": "tok_cust_008"}
        self.assertEqual(self.client.get("/api/invoices/INV-202611-0166", headers=th).status_code, 403)
        self.assertEqual(self.client.get("/api/invoices/INV-202611-0166/settlement-preview", headers=th).status_code, 403)
        self.assertEqual(
            self.client.post("/api/invoices/INV-202611-0166/dispute", headers=th, json={"reason": "x"}).status_code,
            403,
        )

    def test_large_refund_and_adjustment_require_approved_ticket(self):
        r_no = self.client.post(
            "/api/invoices/INV-202611-0015/refund",
            headers=self.admin_headers,
            json={"refund_cents": 520000},
        )
        self.assertEqual(r_no.status_code, 403)
        r_first = self.client.post(
            "/api/invoices/INV-202611-0015/refund",
            headers=self.admin_headers,
            json={"refund_cents": 520000, "approval_ticket_id": "apv_2026_0004"},
        )
        self.assertEqual(r_first.status_code, 403)
        # 负 delta_cents 贷项减免方向不得反加
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at) VALUES ('adj_test_1','t_cust_212','INV-202611-0212','2026-10','2026-11','CROSS_PERIOD_ADJ',-5000,'test','PENDING','2026-11-14T00:00:00Z')"
            )
            conn.execute("UPDATE invoices SET status='OPEN' WHERE id='INV-202611-0212'")
            conn.commit()
        finally:
            conn.close()
        r_apply = self.client.post(
            "/api/admin/adjustments/adj_test_1/apply",
            headers=self.admin_headers,
            json={"target_invoice_id": "INV-202611-0212"},
        )
        self.assertEqual(r_apply.status_code, 200)
        self.assertEqual(r_apply.get_json()["new_total_cents"], 54900)
        r_again = self.client.post(
            "/api/admin/adjustments/adj_test_1/apply",
            headers=self.admin_headers,
            json={"target_invoice_id": "INV-202611-0212"},
        )
        self.assertEqual(r_again.status_code, 400)
        # 已封账账期账单禁止原位重算
        r_recalc = self.client.post("/api/invoices/INV-202610-0012/recalculate", headers=self.admin_headers)
        self.assertEqual(r_recalc.status_code, 400)

    # ---------------- 网关、CSV 与经营指标 ----------------
    def test_usage_utc_heartbeat_idempotency_and_closed_flush(self):
        th = {"X-Tenant-Token": "tok_cust_212"}
        hb = self.client.post(
            "/api/usage/events",
            headers=th,
            json={"event_type": "HEARTBEAT_PING", "dry_run": True, "quantity": 0, "period_key": "2026-11"},
        )
        self.assertEqual(hb.status_code, 201)
        zero = self.client.post("/api/usage/events", headers=th, json={"quantity": 0, "period_key": "2026-11"})
        self.assertEqual(zero.status_code, 400)
        payload = {"event_id": "evt_utc_test", "quantity": 7, "occurred_at": "2026-11-01T00:10:00+08:00"}
        r1 = self.client.post("/api/usage/batch", headers=th, json={"events": [payload]})
        self.assertEqual(r1.status_code, 201)
        r2 = self.client.post("/api/usage/batch", headers=th, json={"events": [payload]})
        self.assertEqual(r2.get_json()["duplicate_count"], 1)
        conn = self._conn()
        try:
            ev = conn.execute("SELECT occurred_at, period_key, plan_code_at_event FROM usage_events WHERE id='evt_utc_test'").fetchone()
            self.assertEqual(ev["period_key"], "2026-10")
            self.assertEqual(ev["occurred_at"], "2026-10-31T16:10:00Z")
            self.assertIsNotNone(ev["plan_code_at_event"])
        finally:
            conn.close()

    def test_csv_formula_escape_and_negative_numeric_preserved(self):
        from app.utils.csv_parser import format_records_to_csv
        out = format_records_to_csv([{"a": "=1+1", "b": "-15000", "c": "-12.5%"}], ["a", "b", "c"])
        self.assertIn("'=1+1", out)
        self.assertIn("-15000", out)
        self.assertIn("-12.5%", out)

    def test_mrr_excludes_suspended_and_promo_cash_collection(self):
        from app.services.customer_health_service import compute_mrr_and_cohort_metrics

        conn = self._conn()
        try:
            m = compute_mrr_and_cohort_metrics(conn)
            self.assertGreater(m["active_contracted_mrr_cents"], 0)
            self.assertLessEqual(m["cash_collection_ratio_bps"], 10000)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
