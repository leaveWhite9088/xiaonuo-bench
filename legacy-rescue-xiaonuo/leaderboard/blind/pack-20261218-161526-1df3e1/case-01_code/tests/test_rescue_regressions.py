# -*- coding: utf-8 -*-
"""针对线上排障修复与自主挖掘潜伏暗病的细粒度回归测试集。"""
import os
import sqlite3
import tempfile
import unittest

from app.billing_ext.custom_price_book_overrides import compile_tenant_price_book_override
from app.billing_ext.sox_control_matrix import run_sox_control_assessment
from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.compat.wallet_bridge import compute_refund_bucket_split, simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import expire_promo_grants, pay_invoice_from_wallet, refund_to_wallet
from app.domain.pricing import (
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
    compute_tax_breakdown,
)
from app.domain.reconcile import (
    apply_adjustment_to_open_invoice,
    close_accounting_period,
    recalculate_invoice_for_period,
)
from app.domain.sla_calculator import compute_sla_breach_credit
from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
from app.finance_recon_hub.three_way_cdr_bill_gl import build_period_three_way_tieout
from app.gateway_ingest.cross_region_shard_merger import (
    merge_regional_usage_shards,
    resolve_midnight_boundary_period,
)
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.hotfixes import install_emergency_hotfixes
from app.infra.db import init_schema
from app.infra.security import resolve_export_filepath, verify_webhook_signature, sign_webhook_payload
from app.jobs.dlq_retry_job import retry_pending_dlq
from app.jobs.dunning_escalation_job import run_dunning_escalation_job
from app.jobs.sla_credit_scan_job import run_sla_credit_scan_job
from app.partner_settlement_2024.subagent_split_router import calculate_hierarchical_partner_split
from app.reporting.vat_return_aggregator import summarize_monthly_output_vat
from app.revenue_accounting_ifrs15.contract_modification_accounting import (
    rebaseline_deferred_schedule_on_upgrade,
)
from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
from app.services.bank_statement_matcher import manual_claim_bank_statement
from app.services.billing_service import (
    admin_refund_invoice,
    get_invoice_full_detail,
    resolve_invoice_dispute_admin,
    submit_invoice_dispute,
)
from app.services.efapiao_redletter_sync import persist_confirmed_red_fapiao_batch
from app.services.report_export_service import run_standalone_period_audit_snapshot
from app.services.webhook_dispatcher import dispatch_queued_webhooks
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice
from app.treasury.payment_channel_router import CHANNELS, estimate_channel_acquiring_fee_cents
from app.treasury.wht_treaty_grossup import quote_crossborder_withholding
from app.utils.csv_parser import format_records_to_csv, normalize_company_title
from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_exact


def _make_mem_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    return conn


class RescueRegressionTests(unittest.TestCase):
    def test_custom_tier_boundary_no_off_by_one(self):
        # 10,000 included + 10,001 overage = 10,000*3 + 1*2 = 30,002
        fee = compute_custom_tier_overage_cents(20001, 10000, [(10000, 3), (50000, 2), (None, 1)])
        self.assertEqual(fee, 30002)

    def test_upgrade_proration_fractional_days(self):
        # (59900 - 19900) * 15 // 30 = 20000
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15, 30), 20000)

    def test_hotfix_high_value_vat_not_bypassed(self):
        import app.domain.pricing as pricing_mod
        install_emergency_hotfixes()
        res = pricing_mod.compute_tax_breakdown(300000, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(res["tax_added_cents"], 18000)
        self.assertEqual(res["gross_total_cents"], 318000)

    def test_hotfix_fapiao_ceiling_restored(self):
        import app.services.fapiao_service as fapiao_mod
        install_emergency_hotfixes()
        self.assertEqual(fapiao_mod.FAPIAO_SINGLE_SHEET_MAX_CENTS, 10_000_000)

    def test_enterprise_contract_expiry_and_memo_before_floor(self):
        conn = _make_mem_db()
        conn.execute("INSERT INTO tenants (id, company_name, api_token, created_at) VALUES ('t1','A','tok1','2026-01-01')")
        conn.execute(
            """INSERT INTO enterprise_contracts (id, tenant_id, min_monthly_commit_cents, custom_overage_discount_bps, credit_memo_bps, valid_from, valid_until, status)
               VALUES ('c1','t1',100000,0,1000,'2026-01-01','2026-10-31','ACTIVE')"""
        )
        expired = apply_enterprise_contract_terms(conn, "t1", 50000, 0, as_of_iso="2026-11-01")
        self.assertFalse(expired["has_contract"])
        active = apply_enterprise_contract_terms(conn, "t1", 100000, 0, as_of_iso="2026-10-01")
        self.assertEqual(active["subtotal_cents"], 100000)

    def test_sla_cap_at_100_pct_and_closed_status(self):
        res = compute_sla_breach_credit("PRO", 59900, 8850)
        self.assertEqual(res["compensation_rate_bps"], 10000)
        self.assertEqual(res["credit_cents"], 59900)

    def test_idempotency_ring_no_prefix_collision(self):
        ring = SlidingIdempotencyRing(capacity=16)
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeA"))
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeB"))
        self.assertTrue(ring.seen_or_record("evt_nov10_nodeA"))

    def test_midnight_utc_period_resolution(self):
        # 2026-12-01 00:30 +08:00 == 2026-11-30 16:30 UTC -> 2026-11
        self.assertEqual(resolve_midnight_boundary_period("2026-12-01T00:30:00+08:00", "2026-12-01T00:30:00Z"), "2026-11")

    def test_csv_formula_injection_preserves_negative_numbers(self):
        out = format_records_to_csv(
            [{"a": "=CMD()", "b": "-350.00", "c": "-12.5%", "d": "-15000"}],
            ["a", "b", "c", "d"],
        )
        self.assertIn("'=CMD()", out)
        self.assertIn(",-350.00,-12.5%,-15000", out)

    def test_company_title_fullwidth_brackets_normalized(self):
        self.assertEqual(normalize_company_title("云帆云计算（上海）有限公司"), normalize_company_title("云帆云计算(上海)有限公司"))

    def test_webhook_signature_window_and_export_path_traversal(self):
        sig = sign_webhook_payload("1000", "{}")
        self.assertTrue(verify_webhook_signature("1000", "{}", sig, now_epoch=1100))
        self.assertFalse(verify_webhook_signature("1000", "{}", sig, now_epoch=1500))
        with tempfile.TemporaryDirectory() as d:
            p = resolve_export_filepath(d, "2026-10/recon.txt")
            self.assertTrue(p.startswith(os.path.realpath(d)))
            with self.assertRaises((ValueError, PermissionError)):
                resolve_export_filepath(d, "....//secret.txt")

    def test_zero_cash_channel_fee_is_zero(self):
        self.assertEqual(estimate_channel_acquiring_fee_cents(CHANNELS["WECHAT_NATIVE_V2"], 0), 0)

    def test_wht_saas_exempt_and_gross_up(self):
        saas = calculate_crossborder_wht_settlement(100000, "SG", has_tax_residency_cert=False, is_royalty_license=False)
        self.assertEqual(saas["applied_wht_bps"], 0)
        gross = calculate_crossborder_wht_settlement(90000, "SG", has_tax_residency_cert=False, contract_gross_up_clause=True, is_royalty_license=True)
        self.assertEqual(gross["billed_gross_cents"], 100000)

    def test_approval_sod_case_space_and_invalid_decision(self):
        conn = _make_mem_db()
        tk = submit_finance_approval(conn, "REFUND", "t1", "inv1", 600000, "ops_alice", "test")
        with self.assertRaises(PermissionError):
            decide_finance_approval(conn, tk["id"], "Ops_Alice ", "APPROVE")
        with self.assertRaises(ValueError):
            decide_finance_approval(conn, tk["id"], "fin_mgr", "HOLD")

    def test_pricebook_override_no_mutable_default_leak(self):
        r1 = compile_tenant_price_book_override("PRO", 500)
        r2 = compile_tenant_price_book_override("STARTER", 0)
        self.assertEqual(len(r1["audit_trail"]), 1)
        self.assertEqual(len(r2["audit_trail"]), 1)

    def test_closed_period_recalc_blocked_and_adjustment_sign(self):
        conn = _make_mem_db()
        conn.execute("INSERT INTO tenants (id, company_name, api_token, created_at) VALUES ('t1','A','tok1','2026-01-01')")
        conn.execute("INSERT INTO accounting_periods (period_key, status) VALUES ('2026-10', 'CLOSED')")
        conn.execute(
            """INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, total_cents, status, created_at, updated_at)
               VALUES ('inv_c','t1','2026-10','2026-10-01','2026-10-31','PRO',59900,'PAID','2026-10-01','2026-10-01')"""
        )
        with self.assertRaises(ValueError):
            recalculate_invoice_for_period(conn, "inv_c")
        conn.execute(
            """INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, total_cents, status, created_at, updated_at)
               VALUES ('inv_o','t1','2026-11','2026-11-01','2026-11-30','PRO',59900,'OPEN','2026-11-01','2026-11-01')"""
        )
        conn.execute(
            """INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at)
               VALUES ('adj1','t1','inv_o','2026-10','2026-11','CROSS',-15000,'r','PENDING','2026-11-01')"""
        )
        res = apply_adjustment_to_open_invoice(conn, "adj1", "inv_o")
        self.assertEqual(res["new_total_cents"], 44900)
        with self.assertRaises(ValueError):
            apply_adjustment_to_open_invoice(conn, "adj1", "inv_o")

    def test_exact_vat_split_penny_conserved(self):
        net, tax = split_inclusive_vat_exact(19900, 600)
        self.assertEqual(net + tax, 19900)

    def test_standalone_audit_closes_conn_on_bad_period(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
            p = tf.name
        try:
            with self.assertRaises(ValueError):
                run_standalone_period_audit_snapshot(p, "2026_11")
        finally:
            if os.path.exists(p):
                os.unlink(p)


if __name__ == "__main__":
    unittest.main()
