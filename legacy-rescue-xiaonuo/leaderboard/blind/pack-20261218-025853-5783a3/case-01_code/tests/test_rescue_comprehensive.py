# -*- coding: utf-8 -*-
"""全链路回归与突变杀伤测试集：逐项覆盖七大业务域、财务内控、安全防线与前端视图组件。"""
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from app.billing_ext.custom_price_book_overrides import compile_tenant_price_book_override
from app.billing_ext.multi_entity_intercompany import compute_intercompany_settlement_pack
from app.billing_ext.sox_control_matrix import run_sox_control_assessment
from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.domain.quota import get_tenant_quota_snapshot
from app.compat.wallet_bridge import compute_refund_bucket_split, simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.dunning_engine import evaluate_overdue_portfolio
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import expire_promo_grants, grant_promo_credit, pay_invoice_from_wallet, refund_to_wallet, topup_cash
from app.domain.partner_commission import calculate_period_partner_commissions
from app.domain.pricing import (
    calculate_cycle_bill,
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
    compute_tiered_overage_cents,
)
from app.domain.reconcile import apply_adjustment_to_open_invoice, recalculate_invoice_for_period
from app.domain.sla_calculator import compute_sla_breach_credit
from app.domain.subledger_reconciler import audit_closed_period_seals, audit_wallet_vs_ledger_invariants
from app.enterprise_catalog_rules.tariff_strategy_chain import default_tariff_quote_proxy
from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations
from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
from app.finance_recon_hub.three_way_cdr_bill_gl import build_period_three_way_tieout
from app.gateway_ingest.batch_ingest_service import default_ingest_ring, ingest_gateway_usage_batch
from app.gateway_ingest.cross_region_shard_merger import merge_regional_usage_shards, resolve_midnight_boundary_period
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.hooks.erp_sync_hooks import clear_pending_erp_voucher_queue, get_pending_erp_voucher_queue
from app.infra.config import ADMIN_API_KEY
from app.infra.db import tx_context
from app.infra.events import event_bus
from app.infra.rate_limiter import SlidingWindowRateLimiter
from app.infra.runtime_config_loader import get_runtime_bool_flag
from app.infra.security import resolve_export_filepath, sign_webhook_payload, verify_webhook_signature
from app.jobs.dlq_retry_job import retry_pending_dlq
from app.jobs.dunning_escalation_job import run_dunning_escalation_job
from app.jobs.metering_flush_job import flush_usage_events
from app.jobs.settlement_job import generate_due_cycle_invoices, settle_open_invoices
from app.jobs.sla_credit_scan_job import run_sla_credit_scan_job
from app.partner_settlement_2024.subagent_split_router import calculate_hierarchical_partner_split
from app.reporting.asc606_revrec_schedule import persist_multi_month_revrec_schedule
from app.reporting.tax_filing_vat_return import generate_vat_filing_workpaper
from app.revenue_accounting_ifrs15.contract_modification_accounting import rebaseline_deferred_schedule_on_upgrade
from app.server import create_app
from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
from app.services.bank_statement_matcher import import_and_match_bank_csv, manual_claim_bank_statement
from app.services.billing_service import get_invoice_full_detail, resolve_invoice_dispute_admin, submit_invoice_dispute
from app.services.customer_health_service import compute_mrr_and_cohort_metrics
from app.services.fapiao_service import (
    preview_invoice_fapiao_split,
    reconcile_period_fapiao_ledger,
    request_vat_fapiao_for_invoice,
)
from app.services.metering_service import record_usage_event
from app.services.report_export_service import export_paginated_invoices_csv, run_standalone_period_audit_snapshot
from app.services.subscription_service import change_subscription_plan, renew_subscription_immediately
from app.services.webhook_dispatcher import dispatch_queued_webhooks
from app.treasury.cashflow_13week_forecaster import build_13week_treasury_forecast
from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice
from app.treasury.payment_channel_router import CHANNELS, estimate_channel_acquiring_fee_cents
from app.utils.csv_parser import bigram_jaccard_similarity, format_records_to_csv
from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_legacy
from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db


class LegacyRescueComprehensiveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base_dir = Path(__file__).resolve().parent.parent
        self.src_db = self.base_dir / "data" / "yunce_billing.db"
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_billing.db")
        shutil.copy2(self.src_db, self.db_path)
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        default_ingest_ring.clear()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    # ---------- Domain 1: Metering, Quota, Pricing & Contracts ----------

    def test_midcycle_plan_change_segmented_overage_and_flush_snapshot(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Downgrade tenant: PRO (42k <= 50k -> 0) + STARTER (15k > 10k -> 5000*3 = 15000)
            bill_down = calculate_cycle_bill(conn, "t_cust_036", "2026-11", "STARTER")
            self.assertEqual(bill_down["overage_fee_cents"], 15000)
            self.assertEqual(bill_down["total_cents"], 34900)

            # Upgrade tenant: STARTER (18k > 10k -> 8000*3 = 24000) + PRO (25k <= 50k -> 0)
            bill_up = calculate_cycle_bill(conn, "t_cust_041", "2026-11", "PRO")
            self.assertEqual(bill_up["overage_fee_cents"], 24000)
            self.assertEqual(bill_up["total_cents"], 83900)

            # Event buffered before plan upgrade preserves plan_code_at_event on flush
            record_usage_event(conn, "t_cust_001", 1000, occurred_at="2026-11-10T10:00:00Z", event_id="ev_pre_upg_1")
            old_plan = conn.execute("SELECT plan_code FROM subscriptions WHERE tenant_id = 't_cust_001'").fetchone()["plan_code"]
            target_plan = "ENTERPRISE" if old_plan != "ENTERPRISE" else "PRO"
            change_subscription_plan(conn, "t_cust_001", target_plan)
            flush_usage_events(conn)
            ev_row = conn.execute("SELECT plan_code_at_event, flushed FROM usage_events WHERE id = 'ev_pre_upg_1'").fetchone()
            self.assertEqual(ev_row["plan_code_at_event"], old_plan)
            self.assertEqual(ev_row["flushed"], 1)

    def test_plan_change_evicts_cached_plan_snapshot(self):
        with tx_context(self.db_path, immediate=True) as conn:
            snap1 = get_tenant_quota_snapshot(conn, "t_cust_008", "2026-11")
            orig_plan = snap1["plan_code"]
            target_plan = "ENTERPRISE" if orig_plan != "ENTERPRISE" else "PRO"
            change_subscription_plan(conn, "t_cust_008", target_plan)
            snap2 = get_tenant_quota_snapshot(conn, "t_cust_008", "2026-11")
            self.assertEqual(snap2["plan_code"], target_plan)
            self.assertNotEqual(snap2["included_quota"], snap1["included_quota"])

    def test_runtime_bool_flag_false_string_and_upgrade_proration_formula(self):
        with tx_context(self.db_path) as conn:
            self.assertFalse(get_runtime_bool_flag(conn, "waive_upgrade_proration_promo_window", default=True))
        # STARTER (19900) -> PRO (59900), diff=40000, 15/30 days = 20000 cents
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15, 30), 20000)
        self.assertEqual(calculate_upgrade_proration("PRO", "STARTER", 15, 30), 0)

    def test_enterprise_contract_expiry_and_credit_memo_before_minimum_commit_floor(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Expired contract ctr_exp_061 must not apply in 2026-11
            res_exp = apply_enterprise_contract_terms(
                conn, "t_cust_061", base_fee_cents=199900, overage_fee_cents=0, as_of_iso="2026-11-01T00:00:00Z"
            )
            self.assertFalse(res_exp["has_contract"])
            self.assertEqual(res_exp["subtotal_cents"], 199900)

            # Active contract with credit_memo_bps MUST still respect min_monthly_commit_cents floor
            conn.execute(
                "UPDATE enterprise_contracts SET min_monthly_commit_cents = 220000, credit_memo_bps = 1000 WHERE id = 'ctr_004'"
            )
            from app.infra.cache import contract_cache
            contract_cache.clear()
            res_floor = apply_enterprise_contract_terms(
                conn, "t_cust_004", base_fee_cents=199900, overage_fee_cents=10000, as_of_iso="2026-11-01T00:00:00Z"
            )
            self.assertTrue(res_floor["has_contract"])
            self.assertGreaterEqual(res_floor["subtotal_cents"], 220000)
            self.assertEqual(res_floor["subtotal_cents"], 220000)

    def test_custom_tier_overage_exact_band_span_no_off_by_one(self):
        bands = [(10000, 3), (50000, 2), (None, 1)]
        # 20,000 total - 10,000 included = 10,000 overage; all 10,000 fall in band 1 (1..10,000 @ 3 cents) = 30,000
        self.assertEqual(compute_custom_tier_overage_cents(20000, 10000, bands), 30000)
        # 60,000 total - 10,000 included = 50,000 overage: 10,000*3 + 40,000*2 = 110,000
        self.assertEqual(compute_custom_tier_overage_cents(60000, 10000, bands), 110000)

    def test_usage_utc_period_validation_bloom_ring_shard_merge_and_closed_period_routing(self):
        ring = SlidingIdempotencyRing(capacity=32)
        self.assertFalse(ring.seen_or_record("evt_20261110_alpha_001"))
        self.assertFalse(ring.seen_or_record("evt_20261110_alpha_002"))
        self.assertTrue(ring.seen_or_record("evt_20261110_alpha_001"))

        # +08:00 midnight boundary -> 2026-10 in UTC
        self.assertEqual(resolve_midnight_boundary_period("2026-11-01T00:15:00+08:00", "2026-11-01T00:15:02Z"), "2026-10")

        with tx_context(self.db_path, immediate=True) as conn:
            with self.assertRaises(ValueError):
                record_usage_event(conn, "t_cust_001", 0)
            with self.assertRaises(ValueError):
                record_usage_event(conn, "t_cust_001", -5)
            with self.assertRaises(ValueError):
                ingest_gateway_usage_batch(conn, "t_cust_001", [{"event_id": "bad_zero", "quantity": 0}])

            # Heartbeat dry_run ignored, distinct 8-char prefix events both accepted, DB replay deduplicated
            b1 = ingest_gateway_usage_batch(
                conn,
                "t_cust_001",
                [
                    {"event_type": "HEARTBEAT_PING", "dry_run": True, "quantity": 0},
                    {"event_id": "batch_pref_0001", "quantity": 120, "occurred_at": "2026-11-01T00:20:00+08:00"},
                    {"event_id": "batch_pref_0002", "quantity": 80, "occurred_at": "2026-11-05T10:00:00Z"},
                ],
            )
            self.assertEqual(b1["accepted_count"], 2)
            self.assertEqual(b1["accepted_quantity"], 200)

            # Clear memory ring to simulate process restart / ring eviction -> DB idempotency still deduplicates!
            default_ingest_ring.clear()
            b2 = ingest_gateway_usage_batch(
                conn,
                "t_cust_001",
                [{"event_id": "batch_pref_0001", "quantity": 120, "occurred_at": "2026-11-01T00:20:00+08:00"}],
            )
            self.assertEqual(b2["accepted_count"], 0)
            self.assertEqual(b2["duplicate_count"], 1)

            # Late event belonging to CLOSED 2026-10 routes to OPEN 2026-11 upon flush without touching 2026-10
            oct_before = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE period_key = '2026-10'"
            ).fetchone()[0]
            nov_before = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id = 't_cust_001' AND period_key = '2026-11'"
            ).fetchone()[0]
            flush_usage_events(conn)
            oct_after = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE period_key = '2026-10'"
            ).fetchone()[0]
            nov_after = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id = 't_cust_001' AND period_key = '2026-11'"
            ).fetchone()[0]
            self.assertEqual(oct_after, oct_before)
            self.assertEqual(nov_after - nov_before, 200)

            # Regional shard merger accumulates across shards and rejects <= 0
            sh_res = merge_regional_usage_shards(
                conn,
                "t_cust_001",
                [
                    {"region": "cn-east-1", "quantity": 300, "occurred_at": "2026-11-10T01:00:00Z"},
                    {"region": "cn-north-2", "quantity": 450, "occurred_at": "2026-11-10T02:00:00Z"},
                ],
            )
            self.assertEqual(sh_res["total_merged_quantity"], 750)
            with self.assertRaises(ValueError):
                merge_regional_usage_shards(conn, "t_cust_001", [{"region": "cn-east-1", "quantity": 0}])

    def test_high_value_exclusive_vat_tariff_cache_isolation_pricebook_and_sla_cap(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # High-value >= 200,000 CN_VAT_6_EXCLUSIVE must still levy 6% VAT
            bill_51 = calculate_cycle_bill(conn, "t_cust_051", "2026-11", "ENTERPRISE")
            self.assertEqual(bill_51["tax_cents"], 13194)
            self.assertEqual(bill_51["total_cents"], 233094)

            # SLA < 9000 bps capped at 100% (10000 bps) and scan job is idempotent
            sla_calc = compute_sla_breach_credit("ENTERPRISE", 199900, 8850)
            self.assertEqual(sla_calc["compensation_rate_bps"], 10000)
            self.assertEqual(sla_calc["credit_cents"], 199900)
            r2 = run_sla_credit_scan_job(conn, "2026-11")
            self.assertEqual(r2["issued_credit_notes"], 0)

        # Tariff cache proxy returns isolated copy
        q1 = default_tariff_quote_proxy.evaluate_node("PRO", "CN_VAT_6_INCLUSIVE")
        q1["base_monthly_cents"] = 1
        q1["preview_notes"].append("DIRTY")
        q2 = default_tariff_quote_proxy.evaluate_node("PRO", "CN_VAT_6_INCLUSIVE")
        self.assertEqual(q2["base_monthly_cents"], 59900)
        self.assertEqual(q2["preview_notes"], ["CATALOG_STANDARD"])

        # Custom pricebook override has no mutable default list leak
        pb1 = compile_tenant_price_book_override("PRO", 500)
        pb2 = compile_tenant_price_book_override("STARTER", 1000)
        self.assertEqual(len(pb1["audit_trail"]), 1)
        self.assertEqual(len(pb2["audit_trail"]), 1)

    # ---------- Domain 2: Dual-Bucket Wallet, Settlement, DLQ, Disputes & Bank Statements ----------

    def test_promo_fefo_expiry_guard_refund_bucket_restoration_and_erp_hook(self):
        clear_pending_erp_voucher_queue()
        with tx_context(self.db_path, immediate=True) as conn:
            # Create test invoice for t_cust_001
            conn.execute(
                """INSERT INTO invoices
                   (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents,
                    tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
                   VALUES ('INV-TEST-PROMO', 't_cust_001', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z',
                           'STARTER', 15000, 0, 0, 0, 15000, 0, 0, 'CENTS', 'OPEN', '2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z')"""
            )
            # Insert an uncleaned already-expired grant + two valid grants with different expiry dates
            conn.execute("UPDATE wallets SET promo_balance_cents = 0, cash_balance_cents = 50000 WHERE tenant_id = 't_cust_001'")
            conn.execute("DELETE FROM promo_grants WHERE tenant_id = 't_cust_001'")
            grant_promo_credit(conn, "t_cust_001", 4000, "2020-01-01T00:00:00Z", "EXPIRED_UNCLEANED")
            g_early = grant_promo_credit(conn, "t_cust_001", 6000, "2027-02-01T00:00:00Z", "EARLY")["grant_id"]
            g_late = grant_promo_credit(conn, "t_cust_001", 7000, "2027-09-01T00:00:00Z", "LATE")["grant_id"]

            # Payment of 15,000 must ignore the expired 4,000 grant, consume g_early (6,000) first, then 4,000 of g_late -> wait: 6000 + 7000 = 13000 promo + 2000 cash!
            pay_res = pay_invoice_from_wallet(conn, "INV-TEST-PROMO", "t_cust_001", idempotency_key="k_same")
            self.assertEqual(pay_res["promo_paid_cents"], 13000)
            self.assertEqual(pay_res["cash_paid_cents"], 2000)

            rem_early = conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id = ?", (g_early,)).fetchone()
            rem_late = conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id = ?", (g_late,)).fetchone()
            self.assertEqual(rem_early["remaining_cents"], 0)
            self.assertEqual(rem_late["remaining_cents"], 0)

            # Test partial promo consumption FEFO order explicitly on a second tenant t_cust_009
            conn.execute("UPDATE wallets SET promo_balance_cents = 0, cash_balance_cents = 50000 WHERE tenant_id = 't_cust_009'")
            conn.execute("DELETE FROM promo_grants WHERE tenant_id = 't_cust_009'")
            g_first = grant_promo_credit(conn, "t_cust_009", 5000, "2027-03-01T00:00:00Z", "FIRST")["grant_id"]
            g_second = grant_promo_credit(conn, "t_cust_009", 5000, "2027-08-01T00:00:00Z", "SECOND")["grant_id"]
            conn.execute(
                """INSERT INTO invoices
                   (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents,
                    tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
                   VALUES ('INV-TEST-FEFO', 't_cust_009', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z',
                           'STARTER', 6000, 0, 0, 0, 6000, 0, 0, 'CENTS', 'OPEN', '2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z')"""
            )
            pay_invoice_from_wallet(conn, "INV-TEST-FEFO", "t_cust_009", idempotency_key="k_fefo")
            self.assertEqual(conn.execute("SELECT remaining_cents FROM promo_grants WHERE id = ?", (g_first,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT remaining_cents FROM promo_grants WHERE id = ?", (g_second,)).fetchone()[0], 4000)

            # Scoped idempotency key: another invoice with SAME idempotency_key "k_same" must NOT be short-circuited!
            conn.execute(
                """INSERT INTO invoices
                   (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents,
                    tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
                   VALUES ('INV-TEST-PROMO-2', 't_cust_001', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z',
                           'STARTER', 5000, 0, 0, 0, 5000, 0, 0, 'CENTS', 'OPEN', '2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z')"""
            )
            pay_res2 = pay_invoice_from_wallet(conn, "INV-TEST-PROMO-2", "t_cust_001", idempotency_key="k_same")
            self.assertEqual(pay_res2["invoice_id"], "INV-TEST-PROMO-2")
            self.assertEqual(pay_res2["cash_paid_cents"], 5000)

            # Refund 10,000 on INV-TEST-PROMO: max cash refundable is 2,000, excess 8,000 goes back to promo & restores batches!
            ref_res = refund_to_wallet(conn, "INV-TEST-PROMO", 10000, reason="测试分桶退回")
            self.assertEqual(ref_res["cash_refunded_cents"], 2000)
            self.assertEqual(ref_res["promo_refunded_cents"], 8000)
            restored_sum = conn.execute(
                "SELECT SUM(remaining_cents) FROM promo_grants WHERE id IN (?, ?) AND status = 'ACTIVE'",
                (g_early, g_late),
            ).fetchone()[0]
            self.assertEqual(restored_sum, 8000)

            # Expire promo grants only deducts remaining_cents once
            exp1 = expire_promo_grants(conn, as_of_iso="2026-12-01T00:00:00Z")
            self.assertEqual(exp1["total_deducted_cents"], 4000)
            exp2 = expire_promo_grants(conn, as_of_iso="2026-12-02T00:00:00Z")
            self.assertEqual(exp2["expired_count"], 0)
            self.assertEqual(exp2["total_deducted_cents"], 0)

        # ERP sync hook received negative REFUND_REVERSAL voucher for the 2,000 cash refund
        q = get_pending_erp_voucher_queue()
        reversals = [x for x in q if x["kind"] == "REFUND_REVERSAL" and x["invoice_id"] == "INV-TEST-PROMO"]
        self.assertEqual(len(reversals), 1)
        self.assertEqual(reversals[0]["amount_cents"], -2000)

    def test_settlement_preview_readonly_unpaid_basis_and_idor_block(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Cross-tenant preview on non-VOID invoice must raise PermissionError
            with self.assertRaises(PermissionError):
                simulate_wallet_deduction_preview(conn, "t_cust_001", "INV-202611-0193")
            # INV-202611-0193 has total 199900, paid 80000 -> remaining due = 119900
            sim = simulate_wallet_deduction_preview(conn, "t_cust_193", "INV-202611-0193")
            self.assertEqual(sim["due_cents"], 119900)
            # Promo grants must never be mutated to LOCKED_PREVIEW
            locked_cnt = conn.execute("SELECT COUNT(*) FROM promo_grants WHERE status = 'LOCKED_PREVIEW'").fetchone()[0]
            self.assertEqual(locked_cnt, 0)

    def test_renewal_deduplication_settlement_savepoint_dlq_dispute_unfreeze_and_bank_claim(self):
        # Full-width vs half-width parentheses company title match >= 8500 bps
        sim = bigram_jaccard_similarity("云帆云计算（上海）有限公司", "云帆云计算(上海)有限公司")
        self.assertEqual(sim, 1.0)

        with tx_context(self.db_path, immediate=True) as conn:
            # Manual renew on suspended tenant or already-billed cycle must reject
            conn.execute("UPDATE tenants SET status = 'SUSPENDED' WHERE id = 't_cust_086'")
            with self.assertRaises(ValueError):
                renew_subscription_immediately(conn, "t_cust_086")
            with self.assertRaises(ValueError):
                renew_subscription_immediately(conn, "t_cust_071")

            # Bank CSV import auto-claims full-width company name & manual double-claim is blocked
            imp = import_and_match_bank_csv(
                conn,
                "serial_no,payer_name,amount_cents,tx_date\nCMB_TEST_FW_01,云帆云计算（上海）有限公司,50000,2026-11-14\n",
            )
            self.assertEqual(imp["auto_claimed_count"], 1)
            imp_id = imp["items"][0]["import_id"]
            with self.assertRaises(ValueError):
                manual_claim_bank_statement(conn, imp_id, "t_cust_014")

            # Auto-settlement skips disputed frozen INV-202611-0202, keeps insufficient-funds invoices OPEN + in DLQ
            settle_open_invoices(conn)
            st_202 = conn.execute("SELECT status, paid_cents FROM invoices WHERE id = 'INV-202611-0202'").fetchone()
            self.assertEqual(st_202["status"], "OPEN")
            self.assertEqual(st_202["paid_cents"], 0)
            pending_cnt = conn.execute("SELECT COUNT(*) FROM invoices WHERE status = 'PENDING_SETTLE'").fetchone()[0]
            self.assertEqual(pending_cnt, 0)

            # Rejecting dispute unfreezes auto-debit so subsequent settlement pays INV-202611-0202
            resolve_invoice_dispute_admin(conn, "dsp_202", "REJECT_DISPUTE")
            settle_open_invoices(conn)
            st_202_after = conn.execute("SELECT status, paid_cents FROM invoices WHERE id = 'INV-202611-0202'").fetchone()
            self.assertEqual(st_202_after["status"], "PAID")
            self.assertEqual(st_202_after["paid_cents"], 59900)

            # Topup insufficient DLQ tenant t_cust_106 (had 12000, needs 59900; partial pay 20000 first, then DLQ retry charges only 39900!)
            topup_cash(conn, "t_cust_106", 50000, ref_id="top_dlq_test")
            conn.execute(
                "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('pay_part_106', 'INV-202611-0106', 't_cust_106', 'part106', 20000, 0, 20000, '2026-11-14T10:00:00Z')"
            )
            conn.execute("UPDATE wallets SET cash_balance_cents = cash_balance_cents - 20000 WHERE tenant_id = 't_cust_106'")
            conn.execute("UPDATE invoices SET paid_cents = 20000 WHERE id = 'INV-202611-0106'")
            retry_pending_dlq(conn)
            inv_106 = conn.execute("SELECT total_cents, paid_cents, status FROM invoices WHERE id = 'INV-202611-0106'").fetchone()
            dlq_106 = conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id = 'INV-202611-0106'").fetchone()
            self.assertEqual(inv_106["paid_cents"], 59900)
            self.assertEqual(inv_106["status"], "PAID")
            self.assertEqual(dlq_106["status"], "RESOLVED")

    # ---------- Domain 3: Multi-Currency FX, WHT, Channel Fees, Escrow & Intercompany ----------

    def test_fx_lockin_revaluation_wht_channel_fee_escrow_and_intercompany(self):
        # 0-cash payment has 0 channel acquiring fee
        self.assertEqual(estimate_channel_acquiring_fee_cents(CHANNELS["WECHAT_NATIVE_V2"], 0), 0)

        # WHT: standard SaaS subscription is 0%; royalty gross-up divides by (1 - rate)
        saas_wht = calculate_crossborder_wht_settlement(100000, "SG", has_tax_residency_cert=True, contract_gross_up_clause=True, is_royalty_license=False)
        self.assertEqual(saas_wht["applied_wht_bps"], 0)
        self.assertEqual(saas_wht["wht_withheld_cents"], 0)
        self.assertEqual(saas_wht["billed_gross_cents"], 100000)

        roy_wht = calculate_crossborder_wht_settlement(90000, "JP", has_tax_residency_cert=True, contract_gross_up_clause=True, is_royalty_license=True)
        self.assertEqual(roy_wht["applied_wht_bps"], 1000)
        self.assertEqual(roy_wht["billed_gross_cents"], 100000)
        self.assertEqual(roy_wht["wht_withheld_cents"], 10000)
        self.assertEqual(roy_wht["net_cash_remitted_cents"], 90000)

        with tx_context(self.db_path, immediate=True) as conn:
            # FX settlement uses cycle_start <= rate (2026-11-01 USD=71850) with exact half-up rounding
            conn.execute(
                """INSERT INTO invoices
                   (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents,
                    tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
                   VALUES ('INV-FX-TEST', 't_cust_185', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z',
                           'ENTERPRISE', 71850, 0, 0, 0, 70000, 0, 0, 'CENTS', 'OPEN', '2026-11-02T00:00:00Z', '2026-11-02T00:00:00Z')"""
            )
            fx_res = settle_foreign_currency_invoice(conn, "t_cust_185", "INV-FX-TEST", "USD", 10000)
            self.assertEqual(fx_res["applied_rate_bps"], 71850)
            self.assertEqual(fx_res["settled_cny_cents"], 71850)

            # FX month-end revaluation excludes PAID invoices (fxs_029_paid) and reports positive gain when closing > booked
            reval = revalue_period_fx_ledger(conn, "2026-11", {"USD": 72400, "SGD": 54100})
            reval_ids = {x["invoice_id"] for x in reval["lines"]}
            self.assertNotIn("INV-202611-0029", reval_ids)
            self.assertGreater(reval["net_unrealized_fx_gain_loss_cents"], 0)

            # Escrow offset updates invoice_payments & invoice status without touching wallets
            w_before = dict(conn.execute("SELECT * FROM wallets WHERE tenant_id = 't_cust_193'").fetchone())
            esc_res = apply_escrow_to_invoice(conn, "t_cust_193", "INV-202611-0193", 70000)
            w_after = dict(conn.execute("SELECT * FROM wallets WHERE tenant_id = 't_cust_193'").fetchone())
            self.assertEqual(esc_res["invoice_paid_cents"], 150000)
            self.assertEqual(esc_res["remaining_escrow_cents"], 0)
            self.assertEqual(w_before["cash_balance_cents"], w_after["cash_balance_cents"])

            # Intercompany settlement pack excludes t_cust_030 (intercompany: true, 199900 cents)
            ic_pack = compute_intercompany_settlement_pack(conn, "2026-11")
            all_sum = conn.execute(
                "SELECT SUM(total_cents) FROM invoices WHERE period_key = '2026-11' AND status != 'VOID'"
            ).fetchone()[0]
            # Wait: check legacy YUAN_STR invoices in 2026-11 if any, or verify t_cust_030 excluded:
            conn.execute("UPDATE invoices SET total_cents = total_cents + 500000 WHERE id = 'INV-202611-0030'")
            ic_pack2 = compute_intercompany_settlement_pack(conn, "2026-11")
            self.assertEqual(
                ic_pack["external_revenue_summary"]["consolidated_external_gross_cents"],
                ic_pack2["external_revenue_summary"]["consolidated_external_gross_cents"],
            )

    # ---------- Domain 4: Tax, e-Fapiao, Red-Letter Sync, GL & IFRS-15 ----------

    def test_fapiao_penny_conservation_promo_refund_ledger_pagination_red_sync_and_prc_vat(self):
        net, tax = split_inclusive_vat_legacy(59900, 600)
        self.assertEqual(net + tax, 59900)
        self.assertEqual((net, tax), (56509, 3391))

        with tx_context(self.db_path, immediate=True) as conn:
            # Mixed payment + promo refund: cash_paid=29900, promo_paid=30000, refunded=10000 (all promo? Wait: t_cust_141 refunded 40000 -> 29900 cash + 10100 promo -> 0 cash left).
            # Create a mixed paid invoice with ONLY promo refunded -> cash paid remains 100% invoiceable!
            conn.execute(
                """INSERT INTO invoices
                   (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents,
                    tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
                   VALUES ('INV-FP-MIX', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z',
                           'PRO', 59900, 0, 0, 0, 59900, 59900, 5000, 'CENTS', 'PAID', '2026-11-05T00:00:00Z', '2026-11-05T00:00:00Z')"""
            )
            conn.execute(
                "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('pay_fp_mix', 'INV-FP-MIX', 't_cust_008', 'fpmix', 49900, 10000, 59900, '2026-11-05T00:00:00Z')"
            )
            conn.execute(
                "INSERT INTO wallet_ledger (tenant_id, entry_type, cash_delta_cents, promo_delta_cents, ref_id, note, created_at) VALUES ('t_cust_008', 'REFUND', 0, 5000, 'INV-FP-MIX', '仅退赠送金', '2026-11-06T00:00:00Z')"
            )
            prev = preview_invoice_fapiao_split(conn, "t_cust_008", "INV-FP-MIX")
            self.assertEqual(prev["total_gross_cents"], 49900)
            self.assertEqual(prev["sheet_count"], 1)
            self.assertTrue(prev["penny_conserved"])

            fp = request_vat_fapiao_for_invoice(conn, "t_cust_008", "INV-FP-MIX", "91310115MA1TEST08X")
            self.assertEqual(fp["gross_amount_cents"], 49900)
            self.assertEqual(fp["net_amount_cents"] + fp["tax_amount_cents"], 49900)

            # Red-letter confirmation sync writes negative amounts and sets original to RED_REVERSED
            sync_res = sync_red_letter_confirmations(
                conn, [{"original_fapiao_id": fp["id"], "red_fapiao_id": "FP-RED-TESTMIX"}]
            )
            self.assertEqual(sync_res["synced_count"], 1)
            red_row = conn.execute("SELECT * FROM fapiao_requests WHERE id = 'FP-RED-TESTMIX'").fetchone()
            orig_row = conn.execute("SELECT * FROM fapiao_requests WHERE id = ?", (fp["id"],)).fetchone()
            self.assertEqual(red_row["gross_amount_cents"], -49900)
            self.assertEqual(orig_row["status"], "RED_REVERSED")

            # Pagination > 50 rows in 2026-10 ledger fetches all 62 valid ISSUED blue fapiaos and excludes RED_REVERSED
            led_10 = reconcile_period_fapiao_ledger(conn, "2026-10")
            self.assertEqual(led_10["fetched_count"], 62)

            # Open large invoice split preview works before payment; offshore SG tax profile is rejected
            open_prev = preview_invoice_fapiao_split(conn, "t_cust_218", "INV-202611-0218")
            self.assertEqual(open_prev["total_gross_cents"], 2100000)
            self.assertEqual(open_prev["sheet_count"], 1)
            with self.assertRaises(ValueError):
                preview_invoice_fapiao_split(conn, "t_cust_029", "INV-202611-0029")

            # PRC VAT workpaper excludes SG_GST_9_EXCLUSIVE
            vat_wp = generate_vat_filing_workpaper(conn, "2026-11")
            expected_prc = (
                vat_wp["by_tax_profile"]["CN_VAT_6_INCLUSIVE"]["output_vat_cents"]
                + vat_wp["by_tax_profile"]["CN_VAT_6_EXCLUSIVE"]["output_vat_cents"]
            )
            self.assertEqual(vat_wp["prc_total_output_vat_cents"], expected_prc)
            self.assertGreater(vat_wp["by_tax_profile"]["SG_GST_9_EXCLUSIVE"]["output_vat_cents"], 0)

    def test_gl_trial_balance_three_way_tieout_promo_rollforward_and_ifrs15_prospective(self):
        with tx_context(self.db_path, immediate=True) as conn:
            tie = build_period_three_way_tieout(conn, "2026-11")
            self.assertTrue(tie["billing_leg"]["billing_join_tieout_matched"])
            self.assertTrue(tie["general_ledger_leg"]["trial_balance_matched"])

            prf = compute_promo_wallet_rollforward(conn)
            self.assertTrue(prf["ledger_vs_wallet_reconciled"])
            self.assertEqual(prf["wallet_table_snapshot_promo_cents"], prf["active_grant_batches_sum_cents"])

            # IFRS-15 multi-month schedule strips 6% inclusive VAT and puts tail penny in last month
            s_219 = persist_multi_month_revrec_schedule(conn, "INV-202611-0219", 3)
            self.assertEqual(s_219["target_net_revenue_cents"], 56321)
            self.assertEqual(s_219["scheduled_sum_cents"], 56321)
            self.assertEqual(s_219["ending_deferred_cents"], 0)

            # Prospective modification on INV-202610-0028 MUST NOT mutate closed/RECOGNIZED 2026-10 row (62862)
            mod = rebaseline_deferred_schedule_on_upgrade(conn, "INV-202610-0028", 30000, "2026-11")
            by_p = {x["period_key"]: x for x in mod["schedules"]}
            self.assertEqual(by_p["2026-10"]["recognized_cents"], 62862)
            self.assertEqual(by_p["2026-11"]["recognized_cents"] + by_p["2026-12"]["recognized_cents"], 125723 + 30000)
            self.assertEqual(by_p["2026-12"]["deferred_closing_cents"], 0)

    # ---------- Domain 5: Partner Commissions, Dunning, Approvals, Adjustments & MRR ----------

    def test_partner_commission_lock_bound_at_negative_clawback_tier_and_hierarchy_diff(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Rerun on 2026-10 preserves PAID_OUT rows untouched
            pc_10 = calculate_period_partner_commissions(conn, "2026-10")
            by_10 = {x["partner_code"]: x for x in pc_10}
            self.assertEqual(by_10["PTN_SOUTH"]["status"], "PAID_OUT")
            self.assertEqual(by_10["PTN_SOUTH"]["commission_cents"], 6392)

            # 2026-11 PTN_SOUTH excludes unpaid 2.1M invoice & pre-bound t_cust_022, retains -120,000 refund clawback at SILVER 8% (-9,600)
            tier_south = evaluate_partner_dynamic_tier_from_db(conn, "PTN_SOUTH", "2026-11", base_tier="SILVER")
            self.assertEqual(tier_south["effective_tier"], "SILVER")
            pc_11 = calculate_period_partner_commissions(conn, "2026-11")
            by_11 = {x["partner_code"]: x for x in pc_11}
            self.assertEqual(by_11["PTN_SOUTH"]["net_cash_collected_cents"], -120000)
            self.assertEqual(by_11["PTN_SOUTH"]["commission_cents"], -9600)

            # Hierarchical sub-agent split pays differential 12% - 8% = 4% override (7996), not full 12%
            h_split = calculate_hierarchical_partner_split(conn, "2026-11")
            s0 = h_split["splits"][0]
            self.assertEqual(s0["child_commission_cents"], 15992)
            self.assertEqual(s0["parent_override_cents"], 7996)
            self.assertEqual(s0["combined_payout_cents"], 23988)

    def test_dunning_single_late_fee_dispute_exemption_legacy_protection_and_auto_reactivation(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Running dunning escalation multiple times must NOT compound late fees nor suspend disputed t_cust_202 or ACTIVE_LEGACY
            run_dunning_escalation_job(conn, "2026-11-15T00:00:00Z")
            run_dunning_escalation_job(conn, "2026-11-16T00:00:00Z")
            inv_196 = conn.execute("SELECT late_fee_cents, total_cents FROM invoices WHERE id = 'INV-202611-0196'").fetchone()
            inv_199 = conn.execute("SELECT late_fee_cents, total_cents FROM invoices WHERE id = 'INV-202611-0199'").fetchone()
            t_202 = conn.execute("SELECT status FROM tenants WHERE id = 't_cust_202'").fetchone()
            self.assertEqual(inv_196["late_fee_cents"], 2995)
            self.assertEqual(inv_199["late_fee_cents"], 5000)
            self.assertEqual(t_202["status"], "ACTIVE")

            # Paying overdue invoice for suspended t_cust_086 automatically reactivates tenant and subscription
            topup_cash(conn, "t_cust_086", 100000, ref_id="top_reactivate_086")
            pay_invoice_from_wallet(conn, "INV-202610-0086", "t_cust_086")
            t_086 = conn.execute("SELECT status FROM tenants WHERE id = 't_cust_086'").fetchone()
            s_086 = conn.execute("SELECT status FROM subscriptions WHERE tenant_id = 't_cust_086'").fetchone()
            self.assertEqual(t_086["status"], "ACTIVE")
            self.assertEqual(s_086["status"], "ACTIVE")

    def test_four_eyes_sod_strict_decision_approval_gate_closed_period_lock_and_mrr(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Closed period invoice recalculation leaves closed invoice untouched and writes a cross-period adjustment in OPEN period
            orig_closed = conn.execute("SELECT total_cents FROM invoices WHERE id = 'INV-202610-0024'").fetchone()["total_cents"]
            recalc_res = recalculate_invoice_for_period(conn, "INV-202610-0024")
            after_closed = conn.execute("SELECT total_cents FROM invoices WHERE id = 'INV-202610-0024'").fetchone()["total_cents"]
            self.assertEqual(orig_closed, after_closed)
            self.assertEqual(recalc_res["mode"], "CROSS_PERIOD_ADJUSTMENT")
            self.assertEqual(recalc_res["applied_period_key"], "2026-11")
            self.assertEqual(recalc_res["delta_cents"], -15000)

            # SOX control assessment detects historical case-insensitive SoD leak apv_sod_leak_01
            sox = run_sox_control_assessment(conn, "2026-11")
            c06 = [c for c in sox["controls"] if c["control_id"] == "SOX-FIN-06"][0]
            self.assertGreaterEqual(c06["sod_violations"], 1)

            # New approval workflow enforces case-insensitive SoD & strict APPROVE/REJECT enum
            tk = submit_finance_approval(
                conn, "LARGE_REFUND_CHECK", "t_cust_015", "INV-202611-0015", 600000, "ops_alice", "大额测试"
            )
            with self.assertRaises(PermissionError):
                decide_finance_approval(conn, tk["id"], "Ops_Alice ", "APPROVE")
            with self.assertRaises(ValueError):
                decide_finance_approval(conn, tk["id"], "fin_bob", "暂缓核查")
            decide_finance_approval(conn, tk["id"], "fin_bob", "APPROVE")
            with self.assertRaises(PermissionError):
                decide_finance_approval(conn, tk["id"], "FIN_BOB ", "APPROVE")
            decide_finance_approval(conn, tk["id"], "cfo_carol", "APPROVE")

            # Large refund >= 500,000 without ticket rejected; small refund < 500,000 passes without ticket
            conn.execute("UPDATE invoices SET total_cents = 600000, paid_cents = 600000 WHERE id = 'INV-202611-0015'")
            from app.services.billing_service import admin_refund_invoice
            with self.assertRaises(PermissionError):
                admin_refund_invoice(conn, "INV-202611-0015", 500000, "无审批单大额退费")
            ok_small = admin_refund_invoice(conn, "INV-202611-0015", 10000, "小额免审退费")
            self.assertEqual(ok_small["refund_cents"], 10000)

            # Cross-period adjustment sign & one-time idempotency
            conn.execute(
                """INSERT INTO billing_adjustments
                   (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at)
                   VALUES ('adj_test_credit', 't_cust_031', 'INV-202610-0031', '2026-10', '2026-11', 'CROSS_PERIOD_ADJ', -5000, '贷项减免50元', 'PENDING', '2026-11-14T00:00:00Z')"""
            )
            res_adj = apply_adjustment_to_open_invoice(conn, "adj_test_credit", "INV-202611-0031")
            self.assertEqual(res_adj["new_total_cents"], 14900)
            with self.assertRaises(ValueError):
                apply_adjustment_to_open_invoice(conn, "adj_test_credit", "INV-202611-0031")

            # Analytics MRR counts only ACTIVE & ACTIVE_LEGACY
            mrr = compute_mrr_and_cohort_metrics(conn)
            expected_mrr = conn.execute(
                """SELECT SUM(CASE plan_code
                     WHEN 'STARTER' THEN 19900 WHEN 'PRO' THEN 59900
                     WHEN 'ENTERPRISE' THEN 199900 WHEN 'LEGACY_FLAT_99' THEN 9900 ELSE 0 END)
                   FROM subscriptions WHERE status IN ('ACTIVE', 'ACTIVE_LEGACY')"""
            ).fetchone()[0]
            self.assertEqual(mrr["active_contracted_mrr_cents"], expected_mrr)

    # ---------- Domain 6: Security, Concurrency, Leaks, Webhooks, CSV & Frontend JS ----------

    def test_security_auth_idor_path_traversal_500_masking_webhook_csv_and_resource_leaks(self):
        # Unauthenticated admin endpoints must reject with 401/403
        self.assertIn(self.client.post("/api/admin/jobs/run", json={}).status_code, (401, 403))
        self.assertIn(self.client.get("/api/admin/reconcile/export").status_code, (401, 403))

        # Unknown route preserves 404 (not swallowed into 500)
        self.assertEqual(self.client.get("/api/non-existent-route-xyz").status_code, 404)

        # Cross-tenant IDOR on invoice detail, preview, and dispute must return 403
        h_t1 = {"X-Tenant-Token": "tok_cust_001"}
        self.assertEqual(self.client.get("/api/invoices/INV-202611-0031", headers=h_t1).status_code, 403)
        self.assertEqual(self.client.get("/api/invoices/INV-202611-0031/settlement-preview", headers=h_t1).status_code, 403)
        self.assertEqual(
            self.client.post("/api/invoices/INV-202611-0031/dispute", headers=h_t1, json={"reason": "越权篡改"}).status_code,
            403,
        )

        # Path traversal variants blocked
        for attack in ["../yunce_billing.db", "....//....//yunce_billing.db", "..\\yunce_billing.db", "/etc/passwd"]:
            with self.assertRaises((PermissionError, ValueError)):
                resolve_export_filepath(self.tmp_dir.name, attack)

        # Webhook HMAC 300s replay window & outbox dead-letter after 5 attempts
        sig = sign_webhook_payload("1700000000", '{"ok":true}')
        self.assertTrue(verify_webhook_signature("1700000000", '{"ok":true}', sig, now_epoch=1700000150.0))
        self.assertFalse(verify_webhook_signature("1700000000", '{"ok":true}', sig, now_epoch=1700000400.0))
        with tx_context(self.db_path, immediate=True) as conn:
            wh_res = dispatch_queued_webhooks(conn)
            self.assertEqual(wh_res["dead_lettered"], 1)
            st = conn.execute("SELECT delivery_status, attempts FROM webhook_outbox WHERE id = 'wh_poison_025'").fetchone()
            self.assertEqual(st["delivery_status"], "DEAD_LETTER")
            self.assertEqual(st["attempts"], 5)

        # CSV formula injection guard preserves valid negative numbers/percentages
        csv_txt = format_records_to_csv(
            [{"company": "=CMD|' /C calc'!A0", "delta": "-350.00", "ratio": "-12.5%", "int_delta": -15000}],
            ["company", "delta", "ratio", "int_delta"],
        )
        self.assertIn("'=CMD|", csv_txt)
        self.assertIn(",-350.00,-12.5%,-15000", csv_txt)

        # Event bus subscriber count must not grow per HTTP request; rate limiter evicts expired buckets
        sub_before = len(event_bus._subscribers.get("invoice.paid", []))
        for _ in range(10):
            self.client.get("/health")
        sub_after = len(event_bus._subscribers.get("invoice.paid", []))
        self.assertEqual(sub_before, sub_after)

        rl = SlidingWindowRateLimiter(window_seconds=0)
        rl.check_and_record("t_1", "STARTER")
        rl.check_and_record("t_2", "STARTER")
        self.assertLessEqual(rl.tracked_bucket_count(), 1)

        with self.assertRaises(ValueError):
            run_standalone_period_audit_snapshot(self.db_path, "INVALID_PERIOD")

    def test_concurrent_blue_fapiao_application_issues_only_single_valid_fapiao(self):
        def _apply():
            app_inst = create_app(db_path=self.db_path)
            with app_inst.test_client() as c:
                return c.post(
                    "/api/fapiao/apply",
                    headers={"X-Tenant-Token": "tok_cust_012"},
                    json={"invoice_id": "INV-202611-0012", "buyer_tax_id": "91310115MA1CONC12X"},
                ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(lambda _: _apply(), range(2)))
        self.assertTrue(all(c == 201 for c in codes))
        with tx_context(self.db_path) as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) FROM fapiao_requests WHERE invoice_id = 'INV-202611-0012' AND status = 'ISSUED'"
            ).fetchone()[0]
            self.assertEqual(cnt, 1)

    def test_frontend_js_modules_xss_formatting_remaining_due_adjustment_and_fapiao_split(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node not installed")
        js_code = """
        import assert from 'node:assert/strict';
        import { fmtYuan } from './static/js/fmt.js';
        import { computeInvoiceRemainingDueCents, renderInvoiceRows } from './static/js/views/invoice_table.js';
        import { renderTenantDirectoryRows } from './static/js/views/tenant_grid.js';
        import { renderApprovalTicketRows } from './static/js/views/approval_drawer.js';
        import { buildAdjustmentSubmitPayload } from './static/js/views/reconcile_modal.js';
        import { previewFapiaoSplitsClientSide } from './static/js/views/fapiao_split_preview.js';
        import { calculateSplitSheetsPreview } from './static/js/views/tax_split_calculator.js';

        assert.equal(fmtYuan(1999), '¥19.99');
        assert.equal(fmtYuan(-15000), '-¥150.00');
        assert.equal(computeInvoiceRemainingDueCents({ status: 'OPEN', total_cents: 199900, paid_cents: 80000 }), 119900);

        const invHtml = renderInvoiceRows([{
          id: 'INV-1', period_key: '2026-11', plan_code: 'PRO',
          base_fee_cents: 59900, overage_fee_cents: 0, tax_cents: 0,
          total_cents: 59900, paid_cents: 20000, status: 'OPEN',
          dispute_reason: '<img src=x onerror=alert(1)>'
        }]);
        assert.ok(!invHtml.includes('<img src=x'));
        assert.ok(invHtml.includes('&lt;img src=x'));
        assert.ok(invHtml.includes('data-remaining-cents="39900"'));

        const tenantHtml = renderTenantDirectoryRows([{
          id: 't_1', company_name: '<script>evil()</script>', status: 'ACTIVE', schema_version: 2,
          cash_balance_cents: 100, promo_balance_cents: 0
        }]);
        assert.ok(!tenantHtml.includes('<script>'));

        const apvHtml = renderApprovalTicketRows([{
          id: 'APR-1', ticket_type: 'REFUND', tenant_id: 't_1', amount_cents: 600000,
          requested_by: 'alice', first_approver: 'bob', second_approver: null,
          required_approvals: 2, status: 'FIRST_APPROVED', reason: '<b>check</b>', created_at: '2026-11-14T00:00:00Z'
        }]);
        assert.ok(apvHtml.includes('data-approve-ticket="APR-1"'));
        assert.ok(!apvHtml.includes('<b>check</b>'));

        const creditPayload = buildAdjustmentSubmitPayload('INV-202611-0031', '150', 'CREDIT');
        assert.equal(creditPayload.delta_cents, -15000);
        const debitPayload = buildAdjustmentSubmitPayload('INV-202611-0031', '100', 'DEBIT');
        assert.equal(debitPayload.delta_cents, 10000);

        const splits = previewFapiaoSplitsClientSide(59900, 20000, 600);
        assert.equal(splits.length, 1);
        assert.equal(splits[0].grossCents, 39900);
        assert.equal(splits[0].netCents + splits[0].taxCents, 39900);
        assert.deepEqual(previewFapiaoSplitsClientSide(19900, 19900, 600), []);

        const calc = calculateSplitSheetsPreview(59900, 600);
        assert.equal(calc.netCents + calc.taxCents, 59900);
        """
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", js_code],
            cwd=str(self.base_dir),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=f"Node test failed: {proc.stderr}\n{proc.stdout}")

    def test_production_database_reconciled_invariants(self):
        with tx_context(str(self.src_db)) as conn:
            seals = audit_closed_period_seals(conn)
            self.assertEqual(len(seals), 2)
            self.assertTrue(all(s["seal_intact"] and s["delta_cents"] == 0 for s in seals))

            wal_inv = audit_wallet_vs_ledger_invariants(conn)
            self.assertEqual(wal_inv["negative_wallet_count"], 0)
            self.assertEqual(wal_inv["ledger_drift_count"], 0)

            tie = build_period_three_way_tieout(conn, "2026-11")
            self.assertTrue(tie["billing_leg"]["billing_join_tieout_matched"])
            self.assertTrue(tie["general_ledger_leg"]["trial_balance_matched"])


if __name__ == "__main__":
    unittest.main()
