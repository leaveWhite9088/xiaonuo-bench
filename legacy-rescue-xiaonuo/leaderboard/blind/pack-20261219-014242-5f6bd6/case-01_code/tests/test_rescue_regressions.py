# -*- coding: utf-8 -*-
"""针对本次事故排查所修复的全部核心缺陷的细粒度回归测试集。"""
from collections import deque
import hashlib
import hmac
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
import unittest

from app.billing_ext.custom_price_book_overrides import compile_tenant_price_book_override
from app.billing_ext.multi_entity_intercompany import compute_intercompany_settlement_pack
from app.billing_ext.sox_control_matrix import run_sox_control_assessment
from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.compat.wallet_bridge import simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.dunning_engine import evaluate_overdue_portfolio
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import expire_promo_grants, pay_invoice_from_wallet, refund_to_wallet
from app.domain.partner_commission import calculate_period_partner_commissions
from app.domain.pricing import (
    calculate_cycle_bill,
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
    compute_tax_breakdown,
)
from app.domain.reconcile import apply_adjustment_to_open_invoice, recalculate_invoice_for_period
from app.domain.sla_calculator import compute_sla_breach_credit
from app.domain.subledger_reconciler import audit_closed_period_seals, audit_wallet_vs_ledger_invariants
from app.enterprise_catalog_rules.tariff_strategy_chain import default_tariff_quote_proxy
from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations
from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
from app.finance_recon_hub.three_way_cdr_bill_gl import build_period_three_way_tieout
from app.gateway_ingest.batch_ingest_service import ingest_gateway_usage_batch
from app.gateway_ingest.cross_region_shard_merger import (
    merge_regional_usage_shards,
    resolve_midnight_boundary_period,
)
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.infra.config import ADMIN_API_KEY
from app.infra.db import get_connection
from app.infra.events import event_bus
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
from app.jobs.settlement_job import generate_due_cycle_invoices, settle_open_invoices
from app.jobs.sla_credit_scan_job import run_sla_credit_scan_job
from app.partner_settlement_2024.subagent_split_router import calculate_hierarchical_partner_split
from app.reporting.asc606_revrec_schedule import persist_multi_month_revrec_schedule
from app.reporting.tax_filing_vat_return import generate_vat_filing_workpaper
from app.revenue_accounting_ifrs15.contract_modification_accounting import (
    rebaseline_deferred_schedule_on_upgrade,
)
from app.server import create_app
from app.services.approval_workflow_service import decide_finance_approval
from app.services.bank_statement_matcher import manual_claim_bank_statement
from app.services.fapiao_service import (
    issue_red_letter_fapiao,
    preview_invoice_fapiao_split,
    reconcile_period_fapiao_ledger,
    request_vat_fapiao_for_invoice,
)
from app.services.report_export_service import (
    export_paginated_invoices_csv,
    run_standalone_period_audit_snapshot,
)
from app.services.subscription_service import renew_subscription_immediately
from app.services.webhook_dispatcher import dispatch_queued_webhooks
from app.treasury.cashflow_13week_forecaster import build_13week_treasury_forecast
from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice
from app.treasury.payment_channel_router import CHANNELS, estimate_channel_acquiring_fee_cents
from app.utils.csv_parser import format_records_to_csv, normalize_company_title
from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db


class RescueRegressionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="yunce_reg_")
        src_db = Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db"
        self.db_path = os.path.join(self.tmp_dir, "yunce_billing.db")
        shutil.copy2(src_db, self.db_path)
        self.conn = get_connection(self.db_path)
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        self.admin_headers = {"X-Admin-Key": ADMIN_API_KEY}

    def tearDown(self):
        try:
            self.conn.close()
        finally:
            shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # --- Pricing, Contracts, Tax & SLA ---
    def test_custom_tier_overage_no_off_by_one(self):
        tiers = [(10, 5), (None, 2)]
        self.assertEqual(compute_custom_tier_overage_cents(100, 100, tiers), 0)
        self.assertEqual(compute_custom_tier_overage_cents(101, 100, tiers), 5)
        self.assertEqual(compute_custom_tier_overage_cents(111, 100, tiers), 52)

    def test_upgrade_proration_uses_exact_remaining_days(self):
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 10, 30), 13333)
        self.assertEqual(calculate_upgrade_proration("PRO", "STARTER", 15, 30), 0)

    def test_segmented_overage_mid_cycle_plan_change(self):
        b31 = calculate_cycle_bill(self.conn, "t_cust_031", "2026-11", "STARTER")
        self.assertEqual((b31["base_fee_cents"], b31["overage_fee_cents"], b31["total_cents"]), (19900, 0, 19900))
        b46 = calculate_cycle_bill(self.conn, "t_cust_046", "2026-11", "PRO")
        self.assertEqual(
            (b46["base_fee_cents"], b46["overage_fee_cents"], b46["tax_cents"], b46["total_cents"]),
            (59900, 20000, 4794, 84694),
        )

    def test_high_value_exclusive_vat_hotfix_neutralized(self):
        tax = compute_tax_breakdown(249900, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(tax["tax_added_cents"], 14994)
        self.assertEqual(tax["gross_total_cents"], 264894)

    def test_expired_enterprise_contract_ignored(self):
        b61 = calculate_cycle_bill(self.conn, "t_cust_061", "2026-11", "ENTERPRISE")
        self.assertEqual(b61["base_fee_cents"], 199900)
        self.assertEqual(b61["total_cents"], 199900)
        b66 = calculate_cycle_bill(self.conn, "t_cust_066", "2026-11", "ENTERPRISE")
        self.assertEqual(b66["overage_fee_cents"], 40000)

    def test_contract_credit_memo_applied_before_min_commit_floor(self):
        self.conn.execute(
            """
            INSERT INTO enterprise_contracts
                (id, tenant_id, min_monthly_commit_cents, custom_overage_discount_bps, credit_memo_bps,
                 credit_limit_cents, signed_by, valid_from, valid_until, status)
            VALUES ('ctr_tmp_floor', 't_cust_008', 200000, 0, 2000, 0, 'ka', '2026-01-01T00:00:00Z', '2027-01-01T00:00:00Z', 'ACTIVE')
            """
        )
        res = apply_enterprise_contract_terms(self.conn, "t_cust_008", 220000, 0, as_of_iso="2026-11-15T00:00:00Z")
        self.assertEqual(res["subtotal_cents"], 200000)

    def test_sla_credit_capped_at_100_pct_and_idempotent(self):
        res = compute_sla_breach_credit("ENTERPRISE", 199900, 8850)
        self.assertEqual(res["compensation_rate_bps"], 10000)
        self.assertEqual(res["credit_cents"], 199900)
        self.conn.execute("UPDATE sla_credit_claims SET status = 'EVALUATED' WHERE id = 'sla_202611_01'")
        before_cnt = self.conn.execute("SELECT COUNT(*) FROM credit_notes WHERE tenant_id = 't_cust_015'").fetchone()[0]
        run_sla_credit_scan_job(self.conn, "2026-11")
        after_cnt = self.conn.execute("SELECT COUNT(*) FROM credit_notes WHERE tenant_id = 't_cust_015'").fetchone()[0]
        self.assertEqual(before_cnt, after_cnt)

    def test_runtime_config_loader_parses_false_string(self):
        self.assertFalse(get_runtime_bool_flag(self.conn, "waive_upgrade_proration_promo_window", default=True))

    def test_tariff_cache_proxy_returns_isolated_copies(self):
        q1 = default_tariff_quote_proxy.evaluate_node("STARTER", "CN_VAT_6_INCLUSIVE")
        q1["base_monthly_cents"] = 1
        q1["preview_notes"].append("MUTATED")
        q2 = default_tariff_quote_proxy.evaluate_node("STARTER", "CN_VAT_6_INCLUSIVE")
        self.assertEqual(q2["base_monthly_cents"], 19900)
        self.assertNotIn("MUTATED", q2["preview_notes"])

    def test_custom_price_book_override_no_mutable_default_leak(self):
        r1 = compile_tenant_price_book_override("STARTER", 500)
        r2 = compile_tenant_price_book_override("PRO", 1000)
        self.assertEqual(len(r1["audit_trail"]), 1)
        self.assertEqual(len(r2["audit_trail"]), 1)

    # --- Wallet, Promo, DLQ, Escrow & Settlement ---
    def test_settlement_preview_is_read_only_and_tenant_scoped(self):
        before = self.conn.execute("SELECT status FROM promo_grants WHERE id = 'pg_cust_156'").fetchone()[0]
        sim = simulate_wallet_deduction_preview(self.conn, "t_cust_156", "INV-202611-0156") if self.conn.execute(
            "SELECT 1 FROM invoices WHERE id='INV-202611-0156'"
        ).fetchone() else None
        after = self.conn.execute("SELECT status FROM promo_grants WHERE id = 'pg_cust_156'").fetchone()[0]
        self.assertEqual(before, "ACTIVE")
        self.assertEqual(after, "ACTIVE")
        with self.assertRaises(PermissionError):
            simulate_wallet_deduction_preview(self.conn, "t_cust_008", "INV-202611-0031")
        self.assertIsNone(sim) if sim is None else self.assertIn("due_cents", sim)

    def test_promo_refund_restores_promo_bucket_and_grants(self):
        self.conn.execute("INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, status, created_at, updated_at) VALUES ('INV-TST-PR', 't_cust_156', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'STARTER', 15000, 0, 0, 0, 15000, 0, 0, 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')")
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 5000, promo_balance_cents = 15000 WHERE tenant_id = 't_cust_156'")
        pay_invoice_from_wallet(self.conn, "INV-TST-PR", "t_cust_156", idempotency_key="tst_pr_1")
        ref = refund_to_wallet(self.conn, "INV-TST-PR", 10000, reason="test")
        self.assertEqual(ref["cash_refunded_cents"], 0)
        self.assertEqual(ref["promo_refunded_cents"], 10000)

    def test_expire_promo_grants_never_double_deducts_or_goes_negative(self):
        self.conn.execute("INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at) VALUES ('pg_tst_exp', 't_cust_008', 10000, 3000, 'ACTIVE', '2026-10-01T00:00:00Z', 'TST', '2026-09-01T00:00:00Z')")
        self.conn.execute("UPDATE wallets SET promo_balance_cents = 3000 WHERE tenant_id = 't_cust_008'")
        r1 = expire_promo_grants(self.conn, as_of_iso="2026-11-15T00:00:00Z")
        self.assertGreaterEqual(r1["total_deducted_cents"], 3000)
        r2 = expire_promo_grants(self.conn, as_of_iso="2026-11-15T00:00:00Z")
        self.assertEqual(r2["total_deducted_cents"], 0)
        bal = self.conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id = 't_cust_008'").fetchone()[0]
        self.assertGreaterEqual(bal, 0)

    def test_dlq_retry_charges_remaining_only_and_skips_disputed(self):
        self.conn.execute("INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at) VALUES ('INV-202611-0202', 't_cust_202', 'disputed', 1, 'PENDING', '2026-11-10T00:00:00Z', '2026-11-10T00:00:00Z')")
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 200000 WHERE tenant_id = 't_cust_202'")
        retry_pending_dlq(self.conn)
        st = self.conn.execute("SELECT status FROM invoices WHERE id = 'INV-202611-0202'").fetchone()[0]
        self.assertEqual(st, "OPEN")

    def test_settle_open_invoices_rolls_back_and_enqueues_dlq(self):
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 0, promo_balance_cents = 0 WHERE tenant_id = 't_cust_106'")
        settle_open_invoices(self.conn)
        inv_st = self.conn.execute("SELECT status FROM invoices WHERE id = 'INV-202611-0106'").fetchone()[0]
        self.assertEqual(inv_st, "OPEN")
        dlq_cnt = self.conn.execute("SELECT COUNT(*) FROM settlement_dlq WHERE invoice_id = 'INV-202611-0106' AND status = 'PENDING'").fetchone()[0]
        self.assertEqual(dlq_cnt, 1)

    def test_escrow_apply_updates_invoice_and_payment_record(self):
        res = apply_escrow_to_invoice(self.conn, "t_cust_193", "INV-202611-0193", 50000)
        self.assertEqual(res["invoice_paid_cents"], 130000)
        self.assertEqual(res["remaining_escrow_cents"], 20000)

    def test_manual_renew_rejects_duplicate_period_invoice(self):
        with self.assertRaises(ValueError):
            renew_subscription_immediately(self.conn, "t_cust_071")

    def test_generate_due_cycle_invoices_skips_duplicate_and_suspended(self):
        self.conn.execute("UPDATE subscriptions SET next_billing_at = '2026-11-01T00:00:00Z' WHERE tenant_id IN ('t_cust_071', 't_cust_086')")
        res = generate_due_cycle_invoices(self.conn, "2026-11-15T00:00:00Z")
        self.assertEqual(res["created_count"], 0)

    # --- Closed Period, Adjustments, Approvals & SoD ---
    def test_closed_period_recalculate_blocked(self):
        with self.assertRaises(ValueError):
            recalculate_invoice_for_period(self.conn, "INV-202609-0012")

    def test_adjustment_sign_and_no_repeat_apply(self):
        self.conn.execute(
            """
            INSERT INTO billing_adjustments
                (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at)
            VALUES ('adj_tst_1', 't_cust_031', 'INV-202610-0031', '2026-10', '2026-11', 'CROSS_PERIOD_ADJ', -5000, 'credit', 'PENDING', '2026-11-13T00:00:00Z')
            """
        )
        res = apply_adjustment_to_open_invoice(self.conn, "adj_tst_1", "INV-202611-0031")
        self.assertEqual(res["new_total_cents"], 14900)
        with self.assertRaises(ValueError):
            apply_adjustment_to_open_invoice(self.conn, "adj_tst_1", "INV-202611-0031")

    def test_approval_sod_case_insensitive_and_sox_detection(self):
        self.conn.execute(
            """
            INSERT INTO approval_tickets
                (id, ticket_type, tenant_id, ref_object_id, amount_cents, requested_by, required_approvals, status, reason, created_at, updated_at)
            VALUES ('apv_tst_sod', 'LARGE_REFUND', 't_cust_008', 'ref', 600000, 'Ops_Bob', 2, 'PENDING', 'tst', '2026-11-13T00:00:00Z', '2026-11-13T00:00:00Z')
            """
        )
        with self.assertRaises(PermissionError):
            decide_finance_approval(self.conn, "apv_tst_sod", " ops_bob ", "APPROVE")
        sox = run_sox_control_assessment(self.conn, "2026-11")
        c6 = [c for c in sox["controls"] if c["control_id"] == "SOX-FIN-06"][0]
        self.assertGreaterEqual(c6["sod_violations"], 1)

    # --- Fapiao, VAT, RevRec, GL, FX & Treasury ---
    def test_fapiao_split_preview_blocks_non_eligible_and_subtracts_promo(self):
        with self.assertRaises(ValueError):
            preview_invoice_fapiao_split(self.conn, "t_cust_188", "INV-202611-0188")
        res = preview_invoice_fapiao_split(self.conn, "t_cust_101", "INV-202611-0101")
        self.assertEqual(res["total_gross_cents"], 150000)

    def test_fapiao_reconcile_paginates_and_excludes_red_reversed(self):
        res = reconcile_period_fapiao_ledger(self.conn, "2026-11")
        self.assertEqual(res["fetched_count"], 1)
        self.assertEqual(res["gross_total_cents"], 59900)

    def test_sync_red_letter_persists_negative_and_flips_blue(self):
        self.conn.execute(
            """
            INSERT INTO fapiao_requests
                (id, tenant_id, invoice_id, fapiao_type, buyer_tax_id, title, net_amount_cents, tax_amount_cents, gross_amount_cents, sheet_count, status, created_at)
            VALUES ('FP-TST-B', 't_cust_091', 'INV-202611-0091', 'VAT_SPECIAL_E', '91310115MA1K', 'T', 56509, 3391, 59900, 1, 'ISSUED', '2026-11-10T00:00:00Z')
            """
        )
        out = sync_red_letter_confirmations(self.conn, [{"original_fapiao_id": "FP-TST-B", "red_fapiao_id": "FP-TST-R"}])
        self.assertEqual(out["synced_count"], 1)
        self.assertEqual(out["records"][0]["gross_amount_cents"], -59900)
        blue_st = self.conn.execute("SELECT status FROM fapiao_requests WHERE id = 'FP-TST-B'").fetchone()[0]
        self.assertEqual(blue_st, "RED_REVERSED")

    def test_vat_workpaper_excludes_non_prc_gst(self):
        wp = generate_vat_filing_workpaper(self.conn, "2026-11")
        sg_vat = wp["by_tax_profile"]["SG_GST_9_EXCLUSIVE"]["output_vat_cents"]
        total_all = sum(b["output_vat_cents"] for b in wp["by_tax_profile"].values())
        self.assertGreater(sg_vat, 0)
        self.assertEqual(wp["prc_total_output_vat_cents"], total_all - sg_vat)

    def test_asc606_and_ifrs15_modification_preserve_recognized_rows(self):
        sched = persist_multi_month_revrec_schedule(self.conn, "INV-202611-0219", 3)
        self.assertEqual(sched["target_net_revenue_cents"], 56321)
        self.assertEqual(sched["ending_deferred_cents"], 0)
        orig_first = self.conn.execute(
            "SELECT recognized_cents FROM deferred_revenue_schedules WHERE invoice_id='INV-202611-0219' AND period_key='2026-11'"
        ).fetchone()[0]
        rebaseline_deferred_schedule_on_upgrade(self.conn, "INV-202611-0219", 10000, "2026-12")
        after_first = self.conn.execute(
            "SELECT recognized_cents FROM deferred_revenue_schedules WHERE invoice_id='INV-202611-0219' AND period_key='2026-11'"
        ).fetchone()[0]
        self.assertEqual(orig_first, after_first)

    def test_fx_settlement_uses_cycle_rate_and_rounding_and_reval_excludes_paid(self):
        self.conn.execute("UPDATE invoices SET status = 'OPEN' WHERE id = 'INV-202611-0185'")
        fx = settle_foreign_currency_invoice(self.conn, "t_cust_185", "INV-202611-0185", "USD", 30000)
        self.assertEqual(fx["applied_rate_bps"], 71850)
        self.assertEqual(fx["settled_cny_cents"], 215550)
        rev = revalue_period_fx_ledger(self.conn, "2026-11", {"USD": 72400, "SGD": 54100})
        inv_ids = [x["invoice_id"] for x in rev["lines"]]
        self.assertNotIn("INV-202611-0029", inv_ids)
        usd_line = [x for x in rev["lines"] if x["invoice_id"] == "INV-202611-0185"][0]
        self.assertGreater(usd_line["unrealized_fx_gain_loss_cents"], 0)

    def test_wht_exempts_saas_and_fixes_gross_up_denom(self):
        saas = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(saas["applied_wht_bps"], 0)
        roy = calculate_crossborder_wht_settlement(90000, "US", has_tax_residency_cert=True, contract_gross_up_clause=True, is_royalty_license=True)
        self.assertEqual(roy["billed_gross_cents"], 100000)
        self.assertEqual(roy["wht_withheld_cents"], 10000)

    def test_channel_fee_zero_on_zero_amount(self):
        self.assertEqual(estimate_channel_acquiring_fee_cents(CHANNELS["WECHAT_NATIVE_V2"], 0), 0)

    def test_cashflow_forecast_excludes_disputed_frozen(self):
        fc = build_13week_treasury_forecast(self.conn)
        raw_sum = self.conn.execute("SELECT SUM(total_cents - paid_cents) FROM invoices WHERE status IN ('OPEN','PAST_DUE')").fetchone()[0]
        self.assertLess(fc["collectible_ar_pool_cents"], raw_sum)

    def test_intercompany_excludes_internal_tenant(self):
        self.conn.execute("UPDATE tenants SET billing_metadata = '{\"intercompany\": true}' WHERE id = 't_cust_031'")
        p1 = compute_intercompany_settlement_pack(self.conn, "2026-11")
        self.conn.execute("UPDATE tenants SET billing_metadata = '{}' WHERE id = 't_cust_031'")
        p2 = compute_intercompany_settlement_pack(self.conn, "2026-11")
        self.assertEqual(
            p2["external_revenue_summary"]["consolidated_external_gross_cents"] - p1["external_revenue_summary"]["consolidated_external_gross_cents"],
            19900,
        )

    # --- Partners, Dunning, Metering, Security, Recon & Reports ---
    def test_partner_commissions_clawback_bound_at_and_subagent_diff(self):
        res = calculate_period_partner_commissions(self.conn, "2026-11")
        south = [x for x in res if x["partner_code"] == "PTN_SOUTH"][0]
        self.assertEqual(south["net_cash_collected_cents"], -120000)
        self.assertEqual(south["commission_cents"], -9600)
        splits = calculate_hierarchical_partner_split(self.conn, "2026-11")["splits"]
        sub = [x for x in splits if x["child_partner_code"] == "PTN_SOUTH_SUB1"][0]
        self.assertEqual(sub["child_commission_cents"], 15992)
        self.assertEqual(sub["parent_override_cents"], 7996)
        dyn = evaluate_partner_dynamic_tier_from_db(self.conn, "PTN_SOUTH", "2026-11", base_tier="SILVER")
        self.assertEqual(dyn["effective_tier"], "SILVER")

    def test_dunning_respects_freeze_and_credit_shield(self):
        self.conn.execute("UPDATE invoices SET status = 'OPEN', cycle_end = '2026-11-04T00:00:00Z', late_fee_cents = 0, paid_cents = 0, total_cents = 199900 WHERE id = 'INV-202611-0061'")
        self.conn.execute("INSERT OR REPLACE INTO enterprise_contracts (id, tenant_id, min_monthly_commit_cents, custom_overage_discount_bps, credit_memo_bps, credit_limit_cents, signed_by, valid_from, valid_until, status) VALUES ('ctr_dunn_tst', 't_cust_061', 0, 0, 0, 500000, 'ka', '2026-01-01T00:00:00Z', '2027-01-01T00:00:00Z', 'ACTIVE')")
        pf = evaluate_overdue_portfolio(self.conn, as_of_iso="2026-11-14T00:00:00Z", persist_cases=False)
        inv_ids = [x["invoice_id"] for x in pf.get("cases", [])]
        self.assertNotIn("INV-202611-0202", inv_ids)
        c61 = [x for x in pf.get("cases", []) if x["invoice_id"] == "INV-202611-0061"]
        self.assertTrue(len(c61) == 1 and c61[0]["credit_shield_applied"] is True)
        run_dunning_escalation_job(self.conn, "2026-11-20T00:00:00Z")
        t202 = self.conn.execute("SELECT status FROM tenants WHERE id = 't_cust_202'").fetchone()[0]
        self.assertEqual(t202, "ACTIVE")

    def test_gateway_ring_no_prefix_collision_and_utc_tz_and_shard_sum(self):
        ring = SlidingIdempotencyRing(capacity=16)
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeA"))
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeB"))
        self.assertEqual(resolve_midnight_boundary_period("2026-11-01T02:00:00+08:00", "2026-11-01T02:00:00+08:00"), "2026-10")
        b = ingest_gateway_usage_batch(self.conn, "t_cust_008", [
            {"event_type": "HEARTBEAT_PING", "dry_run": True, "quantity": 0},
            {"event_id": "evt_tst_0001", "quantity": 50, "occurred_at": "2026-11-10T00:00:00Z"},
            {"event_id": "evt_tst_0001", "quantity": 50, "occurred_at": "2026-11-10T00:00:00Z"},
            {"event_id": "evt_tst_0002", "quantity": 75, "occurred_at": "2026-11-10T00:00:00Z"},
        ])
        self.assertEqual(b["accepted_count"], 2)
        self.assertEqual(b["duplicate_count"], 1)
        self.assertEqual(b["accepted_quantity"], 125)
        with self.assertRaises(ValueError):
            ingest_gateway_usage_batch(self.conn, "t_cust_008", [{"quantity": 0}])
        m = merge_regional_usage_shards(self.conn, "t_cust_008", [
            {"quantity": 100, "occurred_at": "2026-11-10T00:00:00Z", "metric_code": "API_CALLS"},
            {"quantity": 250, "occurred_at": "2026-11-10T00:00:00Z", "metric_code": "API_CALLS"},
        ])
        self.assertEqual(m["total_merged_quantity"], 350)

    def test_late_flush_redirects_closed_period_to_open(self):
        before_sum = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id = 't_cust_008' AND period_key = '2026-11'"
        ).fetchone()[0]
        self.conn.execute("INSERT INTO usage_events (id, tenant_id, metric_code, quantity, occurred_at, period_key, flushed, plan_code_at_event) VALUES ('ue_late_tst', 't_cust_008', 'API_CALLS', 500, '2026-10-31T23:59:00Z', '2026-10', 0, 'STARTER')")
        flush_usage_events(self.conn)
        row = self.conn.execute("SELECT flushed FROM usage_events WHERE id = 'ue_late_tst'").fetchone()
        self.assertEqual(row["flushed"], 1)
        after_sum = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id = 't_cust_008' AND period_key = '2026-11'"
        ).fetchone()[0]
        self.assertEqual(after_sum - before_sum, 500)

    def test_security_webhook_signature_path_traversal_and_admin_auth(self):
        payload = '{"a":1}'
        old_ts = str(int(time.time()) - 600)
        self.assertFalse(verify_webhook_signature(old_ts, payload, sign_webhook_payload(old_ts, payload)))
        cur_ts = str(int(time.time()))
        self.assertTrue(verify_webhook_signature(cur_ts, payload, sign_webhook_payload(cur_ts, payload)))
        export_root = os.path.join(self.tmp_dir, "exports")
        os.makedirs(export_root, exist_ok=True)
        with self.assertRaises(ValueError):
            resolve_export_filepath(export_root, "../secret.txt")
        self.assertEqual(self.client.post("/api/admin/jobs/run").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/reconcile/export?file=2026-10/recon_digest.txt").status_code, 403)
        self.assertEqual(self.client.get("/nonexistent-route-check").status_code, 404)

    def test_csv_formula_injection_and_company_parens_normalization(self):
        out = format_records_to_csv([{"a": "=SUM(1,2)", "b": "-120.50", "c": -300}], ["a", "b", "c"])
        self.assertIn("'=SUM(1,2)", out)
        self.assertIn(",-120.50,-300", out)
        self.assertEqual(normalize_company_title("云帆云计算（上海）有限公司"), normalize_company_title("云帆云计算(上海)有限公司"))

    def test_bank_double_claim_blocked_and_webhook_dead_letter(self):
        with self.assertRaises(ValueError):
            manual_claim_bank_statement(self.conn, "bsi_0214", "t_cust_214", operator="tester")
        self.conn.execute("UPDATE webhook_outbox SET delivery_status = 'QUEUED', attempts = 4 WHERE id = 'wh_poison_025'")
        wh = dispatch_queued_webhooks(self.conn)
        self.assertEqual(wh["dead_lettered"], 1)

    def test_rate_limiter_evicts_and_event_bus_no_leak_and_export_pagination(self):
        rl = SlidingWindowRateLimiter()
        rl.check_and_record("t_exp_1", "STARTER")
        rl._hits["t_exp_1"] = deque([time.monotonic() - 120.0])
        self.assertEqual(rl.tracked_bucket_count(), 0)
        before_subs = len(event_bus._subscribers.get("invoice.paid", []))
        self.client.get("/health")
        self.client.get("/health")
        after_subs = len(event_bus._subscribers.get("invoice.paid", []))
        self.assertEqual(before_subs, after_subs)
        p1 = export_paginated_invoices_csv(self.conn, "2026-11", page=1, page_size=50)
        p2 = export_paginated_invoices_csv(self.conn, "2026-11", page=2, page_size=50)
        self.assertTrue(len(p1) > 0 and len(p2) > 0)
        with self.assertRaises(ValueError):
            run_standalone_period_audit_snapshot(self.db_path, "2026_11")

    def test_reconciled_database_invariants(self):
        seals = audit_closed_period_seals(self.conn)
        self.assertTrue(all(s["seal_intact"] for s in seals))
        wal = audit_wallet_vs_ledger_invariants(self.conn)
        self.assertEqual(wal["negative_wallet_count"], 0)
        self.assertEqual(wal["ledger_drift_count"], 0)
        prf = compute_promo_wallet_rollforward(self.conn)
        self.assertTrue(prf["ledger_vs_wallet_reconciled"])
        tw = build_period_three_way_tieout(self.conn, "2026-11")
        self.assertTrue(tw["billing_leg"]["billing_join_tieout_matched"])
        self.assertTrue(tw["general_ledger_leg"]["trial_balance_matched"])
        gl = generate_gl_entries_for_period(self.conn, "2026-11")
        self.assertTrue(gl["balanced"])
        leg_cnt = self.conn.execute("SELECT COUNT(*) FROM tenants WHERE status = 'ACTIVE_LEGACY'").fetchone()[0]
        self.assertEqual(leg_cnt, 20)

    def test_pay_invoice_idempotent_replay_on_paid_and_distinct_invoice(self):
        r1 = pay_invoice_from_wallet(self.conn, "INV-202611-0003", "t_cust_003", idempotency_key="same_key_1")
        r2 = pay_invoice_from_wallet(self.conn, "INV-202611-0003", "t_cust_003", idempotency_key="same_key_1")
        self.assertEqual(r1["payment_id"], r2["payment_id"])
        self.assertEqual(r2["status"], "PAID")
        r3 = pay_invoice_from_wallet(self.conn, "INV-202611-0027", "t_cust_027", idempotency_key="same_key_1")
        self.assertNotEqual(r1["payment_id"], r3["payment_id"])

    def test_issue_red_letter_rejects_void_and_red_issued(self):
        with self.assertRaises(ValueError):
            issue_red_letter_fapiao(self.conn, "FP-202611-0212B")
        with self.assertRaises(ValueError):
            issue_red_letter_fapiao(self.conn, "FP-RED-0208")

    def test_fapiao_split_over_100k_penny_conserved(self):
        self.conn.execute(
            "UPDATE invoices SET base_fee_cents = 15000000, total_cents = 15000000, paid_cents = 15000000, status = 'PAID' WHERE id = 'INV-202611-0003'"
        )
        self.conn.execute(
            "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('p_big_150k', 'INV-202611-0003', 't_cust_003', 'k_big_150k', 15000000, 0, 15000000, '2026-11-10T00:00:00Z')"
        )
        fp = request_vat_fapiao_for_invoice(self.conn, "t_cust_003", "INV-202611-0003", "91310115MA1K38291X")
        pv = preview_invoice_fapiao_split(self.conn, "t_cust_003", "INV-202611-0003")
        self.assertEqual(fp["sheet_count"], 2)
        self.assertEqual(pv["sheet_count"], 2)
        self.assertTrue(pv["penny_conserved"])
        self.assertEqual(fp["net_amount_cents"] + fp["tax_amount_cents"], 15000000)

    def test_closed_period_gl_exporter_preserves_sealed_entries(self):
        before = [dict(r) for r in self.conn.execute("SELECT id, debit_cents, credit_cents FROM gl_journal_entries WHERE period_key = '2026-10' ORDER BY id").fetchall()]
        summary = generate_gl_entries_for_period(self.conn, "2026-10")
        after = [dict(r) for r in self.conn.execute("SELECT id, debit_cents, credit_cents FROM gl_journal_entries WHERE period_key = '2026-10' ORDER BY id").fetchall()]
        self.assertTrue(summary["balanced"])
        self.assertEqual(before, after)

    def test_fapiao_split_preview_fallback_when_no_payment_rows(self):
        self.conn.execute(
            "UPDATE invoices SET paid_cents = total_cents, status = 'PAID' WHERE id = 'INV-202611-0003'"
        )
        pv = preview_invoice_fapiao_split(self.conn, "t_cust_003", "INV-202611-0003")
        self.assertEqual(pv["sheet_count"], 1)
        self.assertGreater(pv["total_gross_cents"], 0)
        self.assertTrue(pv["penny_conserved"])

    def test_csv_sanitizer_handles_tab_cr_and_erp_bridge(self):
        from app.utils.csv_parser import _sanitize_csv_cell
        from app.v2_legacy_adapters.erp_csv_bridge_2025 import export_invoices_for_target_erp

        self.assertTrue(str(_sanitize_csv_cell("\t=1+1")).startswith("'"))
        self.assertTrue(str(_sanitize_csv_cell("\r+cmd")).startswith("'"))
        self.assertEqual(_sanitize_csv_cell("-120.50"), "-120.50")
        csv_out = export_invoices_for_target_erp(
            [{"id": "=SUM(A1)", "tenant_id": "t_1", "period_key": "2026-11", "plan_code": "PRO", "total_cents": 59900, "tax_cents": 0, "status": "OPEN"}],
            erp_dialect="KINGDEE_CLOUD",
        )
        self.assertIn("'=SUM(A1)", csv_out)

    def test_wallet_preview_zero_due_on_paid_void_refunded(self):
        self.assertEqual(simulate_wallet_deduction_preview(self.conn, "t_cust_212", "INV-202611-0212")["due_cents"], 0)
        self.assertEqual(simulate_wallet_deduction_preview(self.conn, "t_cust_208", "INV-202611-0208")["due_cents"], 0)
        self.assertEqual(simulate_wallet_deduction_preview(self.conn, "t_cust_086", "INV-202611-0086")["due_cents"], 0)

    def test_bank_csv_auto_claim_fullwidth_parens_and_dedup(self):
        from app.services.bank_statement_matcher import import_and_match_bank_csv

        before_cash = self.conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id = 't_cust_014'").fetchone()[0]
        csv_text = "serial_no,payer_name,amount_cents,tx_date\nNEWFW20261119001,云帆云计算（上海）有限公司,5000,2026-11-19\n"
        r1 = import_and_match_bank_csv(self.conn, csv_text)
        r2 = import_and_match_bank_csv(self.conn, csv_text)
        after_cash = self.conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id = 't_cust_014'").fetchone()[0]
        self.assertEqual(r1["auto_claimed_count"], 1)
        self.assertEqual(r2["imported_count"], 0)
        self.assertEqual(after_cash - before_cash, 5000)

    def test_due_subscriptions_skips_suspended_tenant(self):
        from app.repos.subscription_repo import list_due_subscriptions

        self.conn.execute("UPDATE tenants SET status = 'SUSPENDED' WHERE id = 't_cust_003'")
        self.conn.execute("UPDATE subscriptions SET status = 'ACTIVE', auto_renew = 1, next_billing_at = '2026-11-01T00:00:00Z' WHERE tenant_id = 't_cust_003'")
        due_tids = {r["tenant_id"] for r in list_due_subscriptions(self.conn, "2026-11-15T00:00:00Z")}
        self.assertNotIn("t_cust_003", due_tids)

    def test_settlement_job_resolves_dlq_and_no_dead_duplicate(self):
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 100000 WHERE tenant_id = 't_cust_106'")
        self.conn.execute("UPDATE settlement_dlq SET status = 'DEAD', retry_count = 3 WHERE invoice_id = 'INV-202611-0111'")
        before_111_cnt = self.conn.execute("SELECT COUNT(*) FROM settlement_dlq WHERE invoice_id = 'INV-202611-0111'").fetchone()[0]
        settle_open_invoices(self.conn)
        st_106 = self.conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id = 'INV-202611-0106'").fetchone()[0]
        after_111_cnt = self.conn.execute("SELECT COUNT(*) FROM settlement_dlq WHERE invoice_id = 'INV-202611-0111'").fetchone()[0]
        self.assertEqual(st_106, "RESOLVED")
        self.assertEqual(before_111_cnt, after_111_cnt)


if __name__ == "__main__":
    unittest.main()
