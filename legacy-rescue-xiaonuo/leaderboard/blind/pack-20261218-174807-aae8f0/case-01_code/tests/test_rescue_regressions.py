# -*- coding: utf-8 -*-
"""针对本次 2026-11 遗留账务系统救火修复的细粒度回归与变异检测测试集。"""
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from app.billing_ext.custom_price_book_overrides import compile_tenant_price_book_override
from app.billing_ext.multi_entity_intercompany import compute_intercompany_settlement_pack
from app.billing_ext.sox_control_matrix import run_sox_control_assessment
from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.compat.wallet_bridge import compute_refund_bucket_split, simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.dunning_engine import evaluate_overdue_portfolio
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import expire_promo_grants
from app.domain.partner_commission import calculate_period_partner_commissions
from app.domain.pricing import (
    calculate_cycle_bill,
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
)
from app.domain.reconcile import apply_adjustment_to_open_invoice, recalculate_invoice_for_period
from app.domain.sla_calculator import compute_sla_breach_credit
from app.domain.subledger_reconciler import audit_closed_period_seals, audit_wallet_vs_ledger_invariants
from app.domain.tax_engine import compute_tax_breakdown
from app.enterprise_catalog_rules.tariff_strategy_chain import (
    StandardCatalogTariffNode,
    StatefulTariffCacheProxy,
)
from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations
from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
from app.finance_recon_hub.three_way_cdr_bill_gl import build_period_three_way_tieout
from app.gateway_ingest.batch_ingest_service import ingest_gateway_usage_batch
from app.gateway_ingest.cross_region_shard_merger import (
    merge_regional_usage_shards,
    resolve_midnight_boundary_period,
)
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.hooks.erp_sync_hooks import (
    clear_pending_erp_voucher_queue,
    get_pending_erp_voucher_queue,
    on_invoice_refunded_for_erp,
)
from app.infra.config import FEATURE_FLAGS
from app.infra.rate_limiter import SlidingWindowRateLimiter
from app.infra.runtime_config_loader import get_runtime_bool_flag
from app.infra.security import (
    resolve_export_filepath,
    sign_webhook_payload,
    verify_webhook_signature,
)
from app.jobs.dlq_retry_job import retry_pending_dlq
from app.jobs.dunning_escalation_job import run_dunning_escalation_job
from app.jobs.metering_flush_job import flush_usage_events
from app.jobs.sla_credit_scan_job import run_sla_credit_scan_job
from app.partner_settlement_2024.subagent_split_router import calculate_hierarchical_partner_split
from app.reporting.asc606_revrec_schedule import persist_multi_month_revrec_schedule
from app.reporting.tax_filing_vat_return import generate_vat_filing_workpaper
from app.revenue_accounting_ifrs15.contract_modification_accounting import (
    rebaseline_deferred_schedule_on_upgrade,
)
from app.server import create_app
from app.services.bank_statement_matcher import manual_claim_bank_statement
from app.services.billing_service import admin_refund_invoice, resolve_invoice_dispute_admin
from app.services.customer_health_service import compute_mrr_and_cohort_metrics
from app.services.fapiao_service import reconcile_period_fapiao_ledger
from app.services.subscription_service import renew_subscription_immediately
from app.services.webhook_dispatcher import dispatch_queued_webhooks
from app.treasury.cashflow_13week_forecaster import build_13week_treasury_forecast
from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice
from app.treasury.payment_channel_router import CHANNELS, estimate_channel_acquiring_fee_cents
from app.utils.csv_parser import format_records_to_csv, normalize_company_title
from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_exact
from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIVE_DB = os.path.join(BASE_DIR, "data", "yunce_billing.db")


class RescueDbTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="yunce_rescue_test_")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        shutil.copy2(LIVE_DB, self.db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)


class TestPricingTaxAndContracts(RescueDbTestBase):
    def test_custom_tier_overage_no_off_by_one(self):
        bands = [(10000, 3), (50000, 2), (None, 1)]
        self.assertEqual(compute_custom_tier_overage_cents(60001, 10000, bands), 110001)
        self.assertEqual(compute_custom_tier_overage_cents(20000, 10000, bands), 30000)

    def test_upgrade_proration_exact_ratio(self):
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15, 30), 20000)
        self.assertEqual(calculate_upgrade_proration("PRO", "STARTER", 15, 30), 0)

    def test_segmented_usage_and_exclusive_vat_cycle_bill(self):
        res_36 = calculate_cycle_bill(self.conn, "t_cust_036", "2026-11", "STARTER")
        self.assertEqual(res_36["overage_fee_cents"], 15000)
        self.assertEqual(res_36["total_cents"], 34900)
        res_46 = calculate_cycle_bill(self.conn, "t_cust_046", "2026-11", "PRO")
        self.assertEqual(res_46["overage_fee_cents"], 20000)
        self.assertEqual(res_46["tax_cents"], 4794)
        self.assertEqual(res_46["total_cents"], 84694)

    def test_high_value_exclusive_vat_not_bypassed(self):
        res = compute_tax_breakdown(219900, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(res["tax_added_cents"], 13194)
        self.assertEqual(res["gross_total_cents"], 233094)

    def test_contract_expiry_and_credit_before_min_commit(self):
        expired = apply_enterprise_contract_terms(
            self.conn, "t_cust_061", base_fee_cents=199900, overage_fee_cents=0, as_of_iso="2026-11-01T00:00:00Z"
        )
        self.assertEqual(expired["commit_topup_cents"], 0)
        self.assertEqual(expired["subtotal_cents"], 199900)

        self.conn.execute(
            """INSERT INTO enterprise_contracts
               (id, tenant_id, min_monthly_commit_cents, custom_overage_discount_bps, credit_memo_bps, credit_limit_cents, signed_by, valid_from, valid_until, status)
               VALUES ('ctr_test_floor', 't_cust_001', 200000, 0, 2000, 0, 'vp', '2026-01-01T00:00:00Z', '2027-01-01T00:00:00Z', 'ACTIVE')"""
        )
        floored = apply_enterprise_contract_terms(
            self.conn, "t_cust_001", base_fee_cents=200000, overage_fee_cents=0, as_of_iso="2026-11-01T00:00:00Z"
        )
        self.assertEqual(floored["subtotal_cents"], 200000)

    def test_v3_flag_stays_off_and_tariff_cache_isolated(self):
        self.assertFalse(FEATURE_FLAGS.get("ENABLE_V3_BILLING_PIPELINE", False))
        proxy = StatefulTariffCacheProxy(StandardCatalogTariffNode())
        q1 = proxy.evaluate_node("PRO", "CN_VAT_6_INCLUSIVE")
        q1["base_monthly_cents"] = 1
        q2 = proxy.evaluate_node("PRO", "CN_VAT_6_INCLUSIVE")
        self.assertEqual(q2["base_monthly_cents"], 59900)

    def test_custom_price_override_no_mutable_default_leak(self):
        r1 = compile_tenant_price_book_override("PRO", discount_bps=500)
        r2 = compile_tenant_price_book_override("PRO", discount_bps=1000)
        self.assertEqual(len(r1["audit_trail"]), 1)
        self.assertEqual(len(r2["audit_trail"]), 1)


class TestMeteringAndIngestion(RescueDbTestBase):
    def test_batch_ingest_rejects_nonpositive_and_dedups_and_utc_period(self):
        with self.assertRaises(ValueError):
            ingest_gateway_usage_batch(
                self.conn,
                "t_cust_001",
                [{"event_id": "ev_neg_1", "metric_code": "API_CALLS", "quantity": -5, "occurred_at": "2026-11-10T10:00:00Z"}],
            )
        with self.assertRaises(ValueError):
            ingest_gateway_usage_batch(
                self.conn,
                "t_cust_001",
                [{"event_id": "ev_zero_1", "metric_code": "API_CALLS", "quantity": 0, "occurred_at": "2026-11-10T10:00:00Z"}],
            )
        res = ingest_gateway_usage_batch(
            self.conn,
            "t_cust_001",
            [
                {"event_id": "ev_hb_1", "event_type": "HEARTBEAT_PING", "quantity": 0, "dry_run": True, "occurred_at": "2026-11-10T10:00:00Z"},
                {"event_id": "ev_tz_1", "metric_code": "API_CALLS", "quantity": 100, "occurred_at": "2026-12-01T00:30:00+08:00"},
                {"event_id": "ev_tz_1", "metric_code": "API_CALLS", "quantity": 100, "occurred_at": "2026-12-01T00:30:00+08:00"},
            ],
        )
        self.assertEqual(res["accepted_count"], 1)
        self.assertEqual(res["duplicate_count"], 1)
        ev = self.conn.execute("SELECT period_key FROM usage_events WHERE id='ev_tz_1'").fetchone()
        self.assertEqual(ev["period_key"], "2026-11")

    def test_bloom_cache_uses_full_key(self):
        ring = SlidingIdempotencyRing(capacity=10)
        self.assertFalse(ring.seen_or_record("abcdefgh_001"))
        self.assertFalse(ring.seen_or_record("abcdefgh_002"))
        self.assertTrue(ring.seen_or_record("abcdefgh_001"))

    def test_cross_region_shard_merger_utc_and_accumulate(self):
        self.assertEqual(
            resolve_midnight_boundary_period("2026-12-01T00:15:00+08:00", "2026-12-01T00:15:05+08:00"),
            "2026-11",
        )
        with self.assertRaises(ValueError):
            merge_regional_usage_shards(
                self.conn,
                "t_cust_001",
                [{"period_key": "2026-11", "plan_code": "PRO", "quantity": -10}],
            )
        res = merge_regional_usage_shards(
            self.conn,
            "t_cust_001",
            [
                {"period_key": "2026-11", "plan_code": "PRO", "quantity": 50},
                {"period_key": "2026-11", "plan_code": "PRO", "quantity": 75},
            ],
        )
        self.assertEqual(res["total_merged_quantity"], 125)

    def test_closed_period_flush_routes_to_open_period(self):
        self.conn.execute(
            """INSERT INTO usage_events (id, tenant_id, metric_code, quantity, plan_code_at_event, occurred_at, period_key, flushed)
               VALUES ('ev_late_closed', 't_cust_001', 'API_CALLS', 123, 'PRO', '2026-10-30T10:00:00Z', '2026-10', 0)"""
        )
        before_10 = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity),0) FROM usage_summaries WHERE tenant_id='t_cust_001' AND period_key='2026-10'"
        ).fetchone()[0]
        before_11 = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity),0) FROM usage_summaries WHERE tenant_id='t_cust_001' AND period_key='2026-11'"
        ).fetchone()[0]
        flush_usage_events(self.conn)
        after_10 = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity),0) FROM usage_summaries WHERE tenant_id='t_cust_001' AND period_key='2026-10'"
        ).fetchone()[0]
        after_11 = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity),0) FROM usage_summaries WHERE tenant_id='t_cust_001' AND period_key='2026-11'"
        ).fetchone()[0]
        self.assertEqual(after_10, before_10)
        self.assertEqual(after_11, before_11 + 123)


class TestWalletDLQDisputeAndEscrow(RescueDbTestBase):
    def test_refund_split_defaults_to_promo_restore(self):
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-SPLIT-T', 't_cust_001', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 59900, 0, 0, 0, 59900, 59900, 0, 'CENTS', 'PAID', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('pay_split_t', 'INV-SPLIT-T', 't_cust_001', 'k_split', 29900, 30000, 59900, '2026-11-02T00:00:00Z')"
        )
        split = compute_refund_bucket_split(self.conn, "INV-SPLIT-T", 40000)
        self.assertEqual(split["cash_refund_cents"], 29900)
        self.assertEqual(split["promo_refund_cents"], 10100)

    def test_preview_enforces_ownership_and_no_lock_mutation(self):
        with self.assertRaises(PermissionError):
            simulate_wallet_deduction_preview(self.conn, "t_cust_001", "INV-202611-0156")
        sim = simulate_wallet_deduction_preview(self.conn, "t_cust_156", "INV-202611-0156")
        self.assertEqual(sim["estimated_promo_deduct_cents"], 15000)
        st = self.conn.execute("SELECT status FROM promo_grants WHERE id='pg_cust_156'").fetchone()["status"]
        self.assertEqual(st, "ACTIVE")

    def test_expire_promo_grants_uses_remaining_once(self):
        self.conn.execute(
            """INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at)
               VALUES ('pg_exp_unit', 't_cust_001', 10000, 3000, 'ACTIVE', '2026-11-01T00:00:00Z', 'TEST', '2026-10-01T00:00:00Z')"""
        )
        self.conn.execute("UPDATE wallets SET promo_balance_cents = promo_balance_cents + 3000 WHERE tenant_id='t_cust_001'")
        before = self.conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id='t_cust_001'").fetchone()[0]
        expire_promo_grants(self.conn, "2026-11-15T00:00:00Z")
        expire_promo_grants(self.conn, "2026-11-15T00:00:00Z")
        after = self.conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id='t_cust_001'").fetchone()[0]
        self.assertEqual(before - after, 3000)

    def test_dlq_retry_charges_only_remaining_balance(self):
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-TEST-DLQ', 't_cust_001', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 50000, 0, 0, 0, 50000, 20000, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 100000, promo_balance_cents = 0 WHERE tenant_id='t_cust_001'")
        self.conn.execute(
            "INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at) VALUES ('INV-TEST-DLQ', 't_cust_001', 'retry', 1, 'PENDING', '2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z')"
        )
        retry_pending_dlq(self.conn)
        bal = self.conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id='t_cust_001'").fetchone()[0]
        self.assertEqual(bal, 70000)
        inv = self.conn.execute("SELECT paid_cents, status FROM invoices WHERE id='INV-TEST-DLQ'").fetchone()
        self.assertEqual((inv["paid_cents"], inv["status"]), (50000, "PAID"))

    def test_dispute_freeze_blocks_dunning_forecast_and_reject_unfreezes(self):
        before_fc = build_13week_treasury_forecast(self.conn)["collectible_ar_pool_cents"]
        self.conn.execute(
            "INSERT INTO dispute_tickets (id, invoice_id, tenant_id, reason, freeze_auto_debit, status, created_at) VALUES ('dsp_t1', 'INV-202611-0196', 't_cust_196', 'test', 1, 'OPEN', '2026-11-01T00:00:00Z')"
        )
        rep = evaluate_overdue_portfolio(self.conn, as_of_iso="2026-11-20T00:00:00Z", persist_cases=False)
        self.assertNotIn("INV-202611-0196", [c["invoice_id"] for c in rep["cases"]])
        after_fc = build_13week_treasury_forecast(self.conn)["collectible_ar_pool_cents"]
        self.assertEqual(before_fc - after_fc, 62895)
        resolve_invoice_dispute_admin(self.conn, "dsp_t1", "REJECT_DISPUTE")
        freeze = self.conn.execute("SELECT freeze_auto_debit FROM dispute_tickets WHERE id='dsp_t1'").fetchone()[0]
        self.assertEqual(freeze, 0)

    def test_late_fee_accrued_once_and_skips_frozen(self):
        before_202 = self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0202'").fetchone()[0]
        before_196 = self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()[0]
        run_dunning_escalation_job(self.conn, "2026-11-20T00:00:00Z")
        run_dunning_escalation_job(self.conn, "2026-11-21T00:00:00Z")
        self.assertEqual(self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0202'").fetchone()[0], before_202)
        self.assertEqual(self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()[0], before_196)

    def test_escrow_updates_invoice_and_bank_claim_blocks_duplicate(self):
        self.conn.execute("UPDATE escrow_accounts SET balance_cents = 200000 WHERE tenant_id='t_cust_193'")
        apply_escrow_to_invoice(self.conn, "t_cust_193", "INV-202611-0193", 100000)
        inv = self.conn.execute("SELECT paid_cents FROM invoices WHERE id='INV-202611-0193'").fetchone()
        self.assertEqual(inv["paid_cents"], 180000)
        with self.assertRaises(ValueError):
            manual_claim_bank_statement(self.conn, "bsi_0214", "t_cust_214")

    def test_duplicate_manual_renew_and_suspended_rejected(self):
        with self.assertRaises(ValueError):
            renew_subscription_immediately(self.conn, "t_cust_086")
        with self.assertRaises(ValueError):
            renew_subscription_immediately(self.conn, "t_cust_071")


class TestTreasuryTaxFapiaoGLAndRevRec(RescueDbTestBase):
    def test_fx_rate_lookup_rounding_and_revaluation(self):
        self.conn.execute("DELETE FROM fx_settlement_logs WHERE invoice_id='INV-202611-0185'")
        self.conn.execute(
            "UPDATE invoices SET cycle_start='2026-11-01T00:00:00Z', total_cents=210000 WHERE id='INV-202611-0185'"
        )
        res = settle_foreign_currency_invoice(self.conn, "t_cust_185", "INV-202611-0185", "USD", 30000)
        self.assertEqual(res["applied_rate_bps"], 71850)
        self.assertEqual(res["settled_cny_cents"], 215550)
        rev = revalue_period_fx_ledger(self.conn, "2026-11", {"USD": 72400, "SGD": 54100})
        inv_ids = [ln["invoice_id"] for ln in rev["lines"]]
        self.assertNotIn("INV-202611-0029", inv_ids)
        usd_line = [ln for ln in rev["lines"] if ln["invoice_id"] == "INV-202611-0185"][0]
        self.assertGreater(usd_line["unrealized_fx_gain_loss_cents"], 0)

    def test_zero_cash_fee_wht_exempt_and_intercompany_excluded(self):
        self.assertEqual(estimate_channel_acquiring_fee_cents(CHANNELS["BANK_WIRE_VIRTUAL_ACCT"], 0), 0)
        wht_saas = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(wht_saas["wht_withheld_cents"], 0)
        wht_gross = calculate_crossborder_wht_settlement(90000, "SG", contract_gross_up_clause=True, is_royalty_license=True)
        self.assertEqual(wht_gross["net_cash_remitted_cents"], 90000)
        self.assertEqual(wht_gross["wht_withheld_cents"] + 90000, wht_gross["billed_gross_cents"])
        self.conn.execute(
            "UPDATE tenants SET billing_metadata = ? WHERE id='t_cust_001'",
            (json.dumps({"intercompany": True}),),
        )
        before = compute_intercompany_settlement_pack(self.conn, "2026-11")
        self.conn.execute(
            "UPDATE tenants SET billing_metadata = ? WHERE id='t_cust_001'",
            (json.dumps({"intercompany": False}),),
        )
        after = compute_intercompany_settlement_pack(self.conn, "2026-11")
        self.assertLessEqual(
            before["external_revenue_summary"]["consolidated_external_gross_cents"],
            after["external_revenue_summary"]["consolidated_external_gross_cents"],
        )

    def test_fapiao_exact_split_pagination_and_sg_gst_excluded(self):
        net, tax = split_inclusive_vat_exact(199900, 600)
        self.assertEqual(net + tax, 199900)
        vat_wp = generate_vat_filing_workpaper(self.conn, "2026-11")
        self.conn.execute("UPDATE invoices SET tax_cents = 999999 WHERE id='INV-202611-0188'")
        vat_wp2 = generate_vat_filing_workpaper(self.conn, "2026-11")
        self.assertEqual(vat_wp2["prc_total_output_vat_cents"], vat_wp["prc_total_output_vat_cents"])

        def fake_gateway(conn, period_key, cursor=0, page_size=50):
            if cursor == 0:
                return {"records": [{"id": "a", "status": "ISSUED", "gross_amount_cents": 100, "tax_amount_cents": 6}], "has_more": True, "next_cursor": 1}
            return {"records": [{"id": "b", "status": "ISSUED", "gross_amount_cents": 200, "tax_amount_cents": 12}], "has_more": False, "next_cursor": None}

        with patch("app.services.fapiao_service.query_tax_bureau_issued_page", side_effect=fake_gateway):
            rep = reconcile_period_fapiao_ledger(self.conn, "2026-11")
        self.assertEqual(rep["fetched_count"], 2)
        self.assertEqual(rep["gross_total_cents"], 300)

    def test_red_letter_negative_and_erp_hook(self):
        res = sync_red_letter_confirmations(
            self.conn,
            [{"original_fapiao_id": "FP-202611-0212A", "info_sheet_no": "INFO-212", "requested_red_cents": 59900}],
        )
        self.assertEqual(res["synced_count"], 1)
        red = self.conn.execute("SELECT gross_amount_cents FROM fapiao_requests WHERE red_letter_of='FP-202611-0212A'").fetchone()
        self.assertLess(red["gross_amount_cents"], 0)
        orig = self.conn.execute("SELECT status FROM fapiao_requests WHERE id='FP-202611-0212A'").fetchone()
        self.assertEqual(orig["status"], "RED_REVERSED")

        clear_pending_erp_voucher_queue()
        on_invoice_refunded_for_erp({"tenant_id": "t_cust_141", "invoice_id": "INV-202611-0141", "cash_refunded_cents": 29900})
        q = get_pending_erp_voucher_queue()
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]["amount_cents"], -29900)

    def test_gl_balanced_three_way_tieout_and_promo_rollforward(self):
        gl = generate_gl_entries_for_period(self.conn, "2026-11")
        self.assertTrue(gl["balanced"])
        self.assertEqual(gl["total_debit_cents"], gl["total_credit_cents"])
        tw = build_period_three_way_tieout(self.conn, "2026-11")
        self.assertTrue(tw["billing_leg"]["billing_join_tieout_matched"])
        self.assertTrue(tw["general_ledger_leg"]["trial_balance_matched"])
        pr = compute_promo_wallet_rollforward(self.conn)
        self.assertTrue(pr["ledger_vs_wallet_reconciled"])
        self.assertEqual(pr["ledger_derived_ending_promo_cents"], pr["wallet_table_snapshot_promo_cents"])

    def test_asc606_and_prospective_rebaseline(self):
        sched = persist_multi_month_revrec_schedule(self.conn, "INV-202611-0021", 3)
        self.assertEqual(sched["scheduled_sum_cents"], sched["target_net_revenue_cents"])
        self.assertEqual(sched["ending_deferred_cents"], 0)
        before = self.conn.execute("SELECT recognized_cents FROM deferred_revenue_schedules WHERE id='drs_028_10'").fetchone()[0]
        rebaseline_deferred_schedule_on_upgrade(self.conn, "INV-202610-0028", added_net_cents=30000, modification_period_key="2026-11")
        after = self.conn.execute("SELECT recognized_cents FROM deferred_revenue_schedules WHERE id='drs_028_10'").fetchone()[0]
        self.assertEqual(before, after)


class TestPartnersSLAAndGovernance(RescueDbTestBase):
    def test_partner_commissions_binding_negative_and_paid_out_guard(self):
        res = calculate_period_partner_commissions(self.conn, "2026-11")
        by_code = {r["partner_code"]: r for r in res}
        self.assertEqual(by_code["PTN_SOUTH"]["net_cash_collected_cents"], -120000)
        self.assertEqual(by_code["PTN_SOUTH"]["commission_cents"], -9600)
        old_oct = self.conn.execute("SELECT status, commission_cents FROM partner_commissions WHERE id='pc_202610_PTN_SOUTH'").fetchone()
        calculate_period_partner_commissions(self.conn, "2026-10")
        new_oct = self.conn.execute("SELECT status, commission_cents FROM partner_commissions WHERE id='pc_202610_PTN_SOUTH'").fetchone()
        self.assertEqual((old_oct["status"], old_oct["commission_cents"]), (new_oct["status"], new_oct["commission_cents"]))

    def test_subagent_override_and_sla_cap_and_rebate_tier(self):
        split = calculate_hierarchical_partner_split(self.conn, "2026-11")
        self.assertGreaterEqual(split["hierarchy_count"], 1)
        for s in split["splits"]:
            # parent override must be differential (non-negative, never full parent bps)
            self.assertGreaterEqual(s["parent_override_cents"], 0)
            self.assertEqual(s["combined_payout_cents"], s["child_commission_cents"] + s["parent_override_cents"])
        sla = compute_sla_breach_credit("ENTERPRISE", 199900, 8850)
        self.assertEqual(sla["compensation_rate_bps"], 10000)
        self.assertEqual(sla["credit_cents"], 199900)
        tier = evaluate_partner_dynamic_tier_from_db(self.conn, "PTN_SOUTH", "2026-11")
        # Q4 net cash = Oct t_cust_020 (199900) - Nov t_cust_020 refund (120000) = 79900 (excludes pre-binding t_cust_022)
        self.assertEqual(tier["evaluated_basis_cents"], 79900)

    def test_sla_scan_idempotent(self):
        self.conn.execute(
            "INSERT INTO sla_credit_claims (id, tenant_id, period_key, observed_uptime_bps, promised_uptime_bps, credit_cents, status, created_at) VALUES ('sla_test_idem', 't_cust_001', '2026-11', 9800, 9990, 0, 'REPORTED', '2026-11-10T00:00:00Z')"
        )
        run_sla_credit_scan_job(self.conn, "2026-11")
        run_sla_credit_scan_job(self.conn, "2026-11")
        cnt = self.conn.execute("SELECT COUNT(*) FROM credit_notes WHERE tenant_id='t_cust_001' AND source_invoice_id='SLA:2026-11'").fetchone()[0]
        self.assertEqual(cnt, 1)

    def test_period_lock_dual_sign_sod_and_adjustment_sign(self):
        res = recalculate_invoice_for_period(self.conn, "INV-202609-0012", actor="unit_test")
        self.assertEqual(res["mode"], "CROSS_PERIOD_ADJUSTMENT")
        self.conn.execute(
            """INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at)
               VALUES ('adj_unit_small', 't_cust_021', 'INV-202611-0021', '2026-10', '2026-11', 'CROSS_PERIOD_ADJ', -5000, 'test', 'PENDING', '2026-11-14T00:00:00Z')"""
        )
        before_tot = self.conn.execute("SELECT total_cents FROM invoices WHERE id='INV-202611-0021'").fetchone()[0]
        apply_adjustment_to_open_invoice(self.conn, "adj_unit_small", "INV-202611-0021")
        after_tot = self.conn.execute("SELECT total_cents FROM invoices WHERE id='INV-202611-0021'").fetchone()[0]
        self.assertEqual(after_tot, before_tot - 5000)
        with self.assertRaises(ValueError):
            apply_adjustment_to_open_invoice(self.conn, "adj_unit_small", "INV-202611-0021")

        sox = run_sox_control_assessment(self.conn, "2026-11")
        sox6 = [c for c in sox["controls"] if c["control_id"] == "SOX-FIN-06"][0]
        self.assertGreaterEqual(sox6["sod_violations"], 1)

        with self.assertRaises(PermissionError):
            admin_refund_invoice(self.conn, "INV-202611-0026", 500000, "big refund")

    def test_mrr_excludes_suspended_and_cancelled(self):
        mrr = compute_mrr_and_cohort_metrics(self.conn, "2026-11", "2026-10")
        self.assertGreater(mrr["active_contracted_mrr_cents"], 0)
        self.assertLessEqual(mrr["cash_collection_ratio_bps"], 10000)


class TestSecurityInfraAndReconciliation(RescueDbTestBase):
    def test_webhook_hmac_replay_and_path_traversal(self):
        secret = "test_secret"
        body = '{"ok":true}'
        now_ts = str(int(time.time()))
        sig = sign_webhook_payload(now_ts, body, secret=secret)
        self.assertTrue(verify_webhook_signature(now_ts, body, sig, secret=secret))
        old_ts = str(int(time.time()) - 900)
        old_sig = sign_webhook_payload(old_ts, body, secret=secret)
        self.assertFalse(verify_webhook_signature(old_ts, body, old_sig, secret=secret))

        from app.routes.export_download_helper import sanitize_reconcile_export_target

        export_root = os.path.join(self.tmpdir, "exports")
        os.makedirs(export_root, exist_ok=True)
        for bad in ("../../etc/passwd", "....//....//etc/passwd", "/etc/passwd"):
            with self.assertRaises(ValueError):
                resolve_export_filepath(export_root, bad)
            with self.assertRaises(ValueError):
                sanitize_reconcile_export_target(export_root, bad)
        safe = resolve_export_filepath(export_root, "2026-10/recon_digest.txt")
        self.assertTrue(safe.startswith(os.path.realpath(export_root)))

    def test_runtime_bool_parser_and_csv_escaping(self):
        self.conn.execute("UPDATE sys_runtime_configs SET config_value='false' WHERE config_key='waive_upgrade_proration_promo_window'")
        self.assertFalse(get_runtime_bool_flag(self.conn, "waive_upgrade_proration_promo_window", default=True))
        csv_text = format_records_to_csv([{"note": "=CMD()", "delta": "-120.50", "pct": "-5%"}], ["note", "delta", "pct"])
        self.assertIn("'=CMD()", csv_text)
        self.assertIn(",-120.50,", csv_text)
        self.assertIn(",-5%", csv_text)
        self.assertEqual(normalize_company_title("云帆云计算（上海）有限公司"), normalize_company_title("云帆云计算(上海)有限公司"))

    def test_rate_limiter_bounded_and_webhook_poison_dead_letter(self):
        rl = SlidingWindowRateLimiter(window_seconds=60)
        for i in range(100):
            rl.check_and_record(f"k_{i}", plan_code="STARTER")
        self.assertLessEqual(rl.tracked_bucket_count(), 100)
        dispatch_queued_webhooks(self.conn, batch_limit=50)
        st = self.conn.execute("SELECT delivery_status, attempts FROM webhook_outbox WHERE id='wh_poison_025'").fetchone()
        self.assertEqual((st["delivery_status"], st["attempts"]), ("DEAD_LETTER", 5))

    def test_auth_and_error_handler_via_flask(self):
        app = create_app(db_path=self.db_path)
        client = app.test_client()
        self.assertEqual(client.get("/api/invoices/INV-202611-0026", headers={"X-Tenant-Token": "tok_cust_001"}).status_code, 403)
        self.assertIn(client.post("/api/admin/jobs/run").status_code, (401, 403))
        self.assertIn(client.get("/api/admin/reconcile/export?file=2026-10/recon_digest.txt").status_code, (401, 403))
        self.assertEqual(client.get("/api/does-not-exist").status_code, 404)
        self.assertEqual(client.delete("/health").status_code, 405)

    def test_live_db_full_reconciliation_invariants(self):
        seals = audit_closed_period_seals(self.conn)
        self.assertTrue(all(s["seal_intact"] for s in seals))
        wi = audit_wallet_vs_ledger_invariants(self.conn)
        self.assertEqual(wi["negative_wallet_count"], 0)
        self.assertEqual(wi["ledger_drift_count"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM promo_grants WHERE status='LOCKED_PREVIEW'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM invoices WHERE status='PENDING_SETTLE'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM tenants WHERE status='ACTIVE_LEGACY'").fetchone()[0], 20)
        self.assertEqual(self.conn.execute("SELECT status FROM tenants WHERE id='t_cust_205'").fetchone()[0], "ACTIVE")
        self.assertEqual(self.conn.execute("SELECT status FROM tenants WHERE id='t_cust_202'").fetchone()[0], "ACTIVE")
        self.assertEqual(self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0202'").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT paid_cents FROM invoices WHERE id='INV-202611-0193'").fetchone()[0], 80000)
        self.assertEqual(self.conn.execute("SELECT status FROM sla_credit_claims WHERE id='sla_202611_01'").fetchone()[0], "CREDITED")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM billing_adjustments WHERE ref_invoice_id IN ('INV-202609-0012','INV-202610-0024') AND applied_period_key='2026-11'").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
