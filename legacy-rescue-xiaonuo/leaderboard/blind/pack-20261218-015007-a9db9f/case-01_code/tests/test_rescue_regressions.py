# -*- coding: utf-8 -*-
"""2026-11 线上排障与账务修复回归单元测试套件。"""
import os
import shutil
import sqlite3
import tempfile
import unittest

from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.compat.wallet_bridge import compute_refund_bucket_split, simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import expire_promo_grants, pay_invoice_from_wallet, refund_to_wallet
from app.domain.pricing import (
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
)
from app.domain.reconcile import apply_adjustment_to_open_invoice, recalculate_invoice_for_period
from app.domain.sla_calculator import compute_sla_breach_credit
from app.domain.tier_overage_calculator import (
    compute_midcycle_upgrade_delta_cents,
    evaluate_cumulative_overage_bands,
)
from app.gateway_ingest.batch_ingest_service import ingest_gateway_usage_batch
from app.gateway_ingest.cross_region_shard_merger import merge_regional_usage_shards
from app.infra.config import DEFAULT_DB_PATH
from app.infra.security import resolve_export_filepath, verify_webhook_signature, sign_webhook_payload
from app.jobs.dlq_retry_job import retry_pending_dlq
from app.jobs.dunning_escalation_job import run_dunning_escalation_job
from app.jobs.settlement_job import settle_open_invoices
from app.routes.export_download_helper import sanitize_reconcile_export_target
from app.server import create_app
from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
from app.services.bank_statement_matcher import manual_claim_bank_statement
from app.services.fapiao_service import reconcile_period_fapiao_ledger
from app.services.metering_service import record_usage_event
from app.services.mrr_cohort_analyzer import summarize_subscription_mrr_snapshot
from app.treasury.clearinghouse_fee_auditor import audit_period_payment_channel_fees
from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice


class RescueRegressionsTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="yunce_rescue_test_")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        shutil.copy2(DEFAULT_DB_PATH, self.db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_custom_tier_overage_inclusive_bounds(self):
        bands = [(10000, 3), (50000, 2), (None, 1)]
        # 10000 included + 10000 overage => 10000 * 3 = 30000
        self.assertEqual(compute_custom_tier_overage_cents(20000, 10000, bands), 30000)
        self.assertEqual(evaluate_cumulative_overage_bands(20000, 10000, bands), 30000)

    def test_upgrade_proration_nonzero_for_partial_month(self):
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15, 30), 20000)
        self.assertEqual(compute_midcycle_upgrade_delta_cents(19900, 59900, 15), 20000)

    def test_sla_credit_capped_at_100_percent(self):
        res = compute_sla_breach_credit("PRO", 59900, 8500)
        self.assertEqual(res["compensation_rate_bps"], 10000)
        self.assertEqual(res["credit_cents"], 59900)

    def test_metering_rejects_zero_quantity_and_converts_utc(self):
        with self.assertRaises(ValueError):
            record_usage_event(self.conn, "t_cust_001", 0)
        res = record_usage_event(
            self.conn, "t_cust_001", 100, occurred_at="2026-11-01T00:30:00+08:00"
        )
        self.assertEqual(res["period_key"], "2026-10")

    def test_batch_ingest_rejects_zero_and_merges_shards_additively(self):
        with self.assertRaises(ValueError):
            ingest_gateway_usage_batch(self.conn, "t_cust_001", [{"quantity": 0}])
        res = merge_regional_usage_shards(
            self.conn,
            "t_cust_001",
            [
                {"quantity": 100, "period_key": "2026-11", "metric_code": "API_CALLS"},
                {"quantity": 250, "period_key": "2026-11", "metric_code": "API_CALLS"},
            ],
        )
        self.assertEqual(res["total_merged_quantity"], 350)

    def test_expire_promo_grants_deducts_remaining_only(self):
        self.conn.execute(
            "INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at) "
            "VALUES ('pg_test_exp', 't_cust_001', 10000, 3000, 'ACTIVE', '2026-10-01T00:00:00Z', 'TEST', '2026-09-01T00:00:00Z')"
        )
        self.conn.execute(
            "UPDATE wallets SET promo_balance_cents = 3000 WHERE tenant_id = 't_cust_001'"
        )
        res = expire_promo_grants(self.conn, as_of_iso="2026-11-15T00:00:00Z")
        self.assertEqual(res["total_deducted_cents"], 3000)
        bal = self.conn.execute(
            "SELECT promo_balance_cents FROM wallets WHERE tenant_id = 't_cust_001'"
        ).fetchone()[0]
        self.assertEqual(bal, 0)

    def test_wallet_preview_read_only_and_idor_protected(self):
        inv = self.conn.execute(
            "SELECT id, tenant_id FROM invoices WHERE period_key = '2026-11' AND status = 'OPEN' LIMIT 1"
        ).fetchone()
        with self.assertRaises(PermissionError):
            simulate_wallet_deduction_preview(self.conn, "t_other_999", inv["id"])

    def test_closed_period_recalculate_blocked(self):
        inv = self.conn.execute(
            "SELECT id FROM invoices WHERE period_key = '2026-10' LIMIT 1"
        ).fetchone()
        with self.assertRaises(ValueError):
            recalculate_invoice_for_period(self.conn, inv["id"])

    def test_approval_sod_normalization_and_decision_validation(self):
        tk = submit_finance_approval(
            self.conn, "REFUND", "t_cust_001", "INV-1", 600000, "alice_fin", "large refund"
        )
        with self.assertRaises(PermissionError):
            decide_finance_approval(self.conn, tk["id"], "  ALICE_FIN ", "APPROVE")
        with self.assertRaises(ValueError):
            decide_finance_approval(self.conn, tk["id"], "bob_fin", "HOLD")

    def test_crossborder_wht_saas_exempt_and_gross_up(self):
        saas = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(saas["applied_wht_bps"], 0)
        self.assertEqual(saas["wht_withheld_cents"], 0)
        royalty = calculate_crossborder_wht_settlement(
            90000, "SG", has_tax_residency_cert=False, contract_gross_up_clause=True, is_royalty_license=True
        )
        self.assertEqual(royalty["billed_gross_cents"], 100000)

    def test_export_path_traversal_blocked(self):
        with self.assertRaises(PermissionError):
            resolve_export_filepath(self.tmpdir, "../../etc/passwd")
        with self.assertRaises(PermissionError):
            sanitize_reconcile_export_target(self.tmpdir, "../secret.txt")

    def test_admin_endpoints_require_auth(self):
        app = create_app(db_path=self.db_path)
        client = app.test_client()
        self.assertIn(client.post("/api/admin/jobs/run").status_code, (401, 403))
        self.assertIn(client.get("/api/admin/reconcile/export").status_code, (401, 403))

    def test_gl_journal_balanced_with_adjustments(self):
        res = generate_gl_entries_for_period(self.conn, "2026-11")
        self.assertTrue(res["balanced"])


if __name__ == "__main__":
    unittest.main()
