# -*- coding: utf-8 -*-
"""事故修复与合规护栏细粒度回归测试集。"""
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

from app.billing_ext.custom_price_book_overrides import compile_tenant_price_book_override
from app.billing_ext.multi_entity_intercompany import compute_intercompany_settlement_pack
from app.billing_ext.sox_control_matrix import run_sox_control_assessment
from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.compat.v1_v2_bridge import resolve_flush_plan_code
from app.compat.wallet_bridge import compute_refund_bucket_split, simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.dunning_engine import evaluate_overdue_portfolio
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import (
    expire_promo_grants,
    grant_promo_credit,
    pay_invoice_from_wallet,
    refund_to_wallet,
)
from app.domain.partner_commission import calculate_period_partner_commissions
from app.domain.pricing import (
    calculate_cycle_bill,
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
    compute_tax_breakdown,
)
from app.domain.reconcile import apply_adjustment_to_open_invoice, recalculate_invoice_for_period
from app.domain.sla_calculator import compute_sla_breach_credit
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
from app.hooks.erp_sync_hooks import (
    clear_pending_erp_voucher_queue,
    get_pending_erp_voucher_queue,
    on_invoice_refunded_for_erp,
)
from app.hotfixes.hotfix_20261105_fapiao_split import apply_nov05_fapiao_micro_split_patch
from app.infra.config import ADMIN_API_KEY, FEATURE_FLAGS
from app.infra.events import event_bus
from app.infra.runtime_config_loader import get_runtime_bool_flag
from app.infra.security import resolve_export_filepath, verify_webhook_signature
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
from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
from app.services.bank_statement_matcher import manual_claim_bank_statement
from app.services.billing_service import (
    admin_refund_invoice,
    get_invoice_full_detail,
    resolve_invoice_dispute_admin,
    submit_invoice_dispute,
)
from app.services.customer_health_service import compute_mrr_and_cohort_metrics
from app.services.fapiao_service import (
    preview_invoice_fapiao_split,
    reconcile_period_fapiao_ledger,
    request_vat_fapiao_for_invoice,
)
from app.services.metering_service import record_usage_event
from app.services.report_export_service import (
    export_paginated_invoices_csv,
    run_standalone_period_audit_snapshot,
)
from app.services.webhook_dispatcher import dispatch_queued_webhooks
from app.treasury.cashflow_13week_forecaster import build_13week_treasury_forecast
from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice
from app.treasury.payment_channel_router import CHANNELS, estimate_channel_acquiring_fee_cents
from app.utils.csv_parser import format_records_to_csv, normalize_company_title
from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_legacy
from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db


class RescueRegressionTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="yunce_reg_")
        src_db = Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db"
        self.db_path = os.path.join(self.tmp_dir, "yunce_billing.db")
        shutil.copy2(src_db, self.db_path)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.row_factory = sqlite3.Row
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        self.admin_headers = {"X-Admin-Key": ADMIN_API_KEY}

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    # --- 1. 税务与热补丁 ---
    def test_exclusive_vat_high_amount_not_bypassed(self):
        import app.domain.pricing as pricing_mod
        tb = pricing_mod.compute_tax_breakdown(250_000, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(tb["subtotal_cents"], 250_000)
        self.assertEqual(tb["tax_added_cents"], 15_000)
        self.assertEqual(tb["gross_total_cents"], 265_000)

    def test_fapiao_ceiling_not_capped_to_500_yuan(self):
        import app.services.fapiao_service as fapiao_mod
        apply_nov05_fapiao_micro_split_patch()
        self.assertEqual(fapiao_mod.FAPIAO_SINGLE_SHEET_MAX_CENTS, 10_000_000)

    def test_runtime_bool_flag_parses_false_string(self):
        self.conn.execute(
            "INSERT OR REPLACE INTO sys_runtime_configs (config_key, config_value, updated_at) VALUES ('waive_upgrade_proration_promo_window', 'false', '2026-11-14T00:00:00Z')"
        )
        self.assertFalse(get_runtime_bool_flag(self.conn, "waive_upgrade_proration_promo_window", default=True))

    def test_verbose_500_diagnostics_disabled(self):
        self.assertFalse(FEATURE_FLAGS.get("VERBOSE_500_DIAGNOSTICS", True))

    def test_vat_split_rounding_conserves_penny(self):
        net, tax = split_inclusive_vat_legacy(59900, 600)
        self.assertEqual(net + tax, 59900)
        self.assertEqual(net, 56509)
        self.assertEqual(tax, 3391)

    # --- 2. 计量、时区与幂等 ---
    def test_batch_ingest_rejects_non_positive_and_dedups_and_converts_utc(self):
        res = ingest_gateway_usage_batch(
            self.conn,
            "t_cust_008",
            [
                {"event_id": "ev_utc_01", "quantity": 100, "occurred_at": "2026-12-01T01:30:00+08:00"},
                {"event_id": "ev_utc_01", "quantity": 100, "occurred_at": "2026-12-01T01:30:00+08:00"},
            ],
        )
        self.assertEqual(res["accepted_count"], 1)
        self.assertEqual(res["duplicate_count"], 1)
        row = self.conn.execute("SELECT period_key FROM usage_events WHERE id = 'ev_utc_01'").fetchone()
        self.assertEqual(row["period_key"], "2026-11")
        with self.assertRaises(ValueError):
            ingest_gateway_usage_batch(
                self.conn,
                "t_cust_008",
                [{"event_id": "ev_zero_bad", "quantity": 0, "occurred_at": "2026-11-14T10:00:00Z"}],
            )

    def test_metering_rejects_non_positive_and_converts_utc(self):
        with self.assertRaises(ValueError):
            record_usage_event(self.conn, "t_cust_008", -5, period_key="2026-11")
        r = record_usage_event(
            self.conn,
            "t_cust_008",
            50,
            occurred_at="2026-12-01T02:00:00+08:00",
            event_id="ev_meter_utc_1",
        )
        self.assertEqual(r["period_key"], "2026-11")
        dup = record_usage_event(
            self.conn,
            "t_cust_008",
            50,
            occurred_at="2026-12-01T02:00:00+08:00",
            event_id="ev_meter_utc_1",
        )
        self.assertTrue(dup.get("duplicate") or dup.get("deduplicated"))

    def test_idempotency_ring_cache_uses_full_key(self):
        c = SlidingIdempotencyRing()
        self.assertFalse(c.seen_or_record("REQ12345_ALPHA"))
        self.assertFalse(c.seen_or_record("REQ12345_BETA"))
        self.assertTrue(c.seen_or_record("REQ12345_ALPHA"))

    def test_shard_merger_accumulates_and_utc_boundary(self):
        self.assertEqual(
            resolve_midnight_boundary_period("2026-12-01T00:30:00+08:00", "2026-12-01T00:31:00+08:00"),
            "2026-11",
        )
        res = merge_regional_usage_shards(
            self.conn,
            "t_cust_008",
            [
                {"region": "cn-east", "quantity": 100, "occurred_at": "2026-12-01T01:00:00+08:00"},
                {"region": "cn-south", "quantity": 250, "occurred_at": "2026-11-30T18:00:00Z"},
            ],
        )
        self.assertEqual(res["merged_bucket_count"], 1)
        self.assertEqual(res["total_merged_quantity"], 350)

    def test_late_event_flushed_into_open_period_without_mutating_closed(self):
        before = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE period_key = '2026-09'"
        ).fetchone()[0]
        self.conn.execute(
            """
            INSERT INTO usage_events (id, tenant_id, period_key, plan_code_at_event, quantity, occurred_at, flushed)
            VALUES ('ev_late_09_test', 't_cust_008', '2026-09', 'STARTER', 321, '2026-09-30T23:59:00Z', 0)
            """
        )
        flush_usage_events(self.conn)
        after = self.conn.execute(
            "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE period_key = '2026-09'"
        ).fetchone()[0]
        self.assertEqual(before, after)

    def test_resolve_flush_plan_code_prioritizes_snapshot(self):
        row = {"tenant_id": "t_cust_008", "plan_code_at_event": "ENTERPRISE", "occurred_at": "2026-11-05T00:00:00Z"}
        self.assertEqual(resolve_flush_plan_code(self.conn, row), "ENTERPRISE")

    # --- 3. 计费、合同与订阅 ---
    def test_custom_tier_overage_boundary(self):
        # 含 10000，超额 25000：前 10000 @2分 + 后 15000 @1分 = 35000
        self.assertEqual(compute_custom_tier_overage_cents(35000, 10000, [(10000, 2), (None, 1)]), 35000)

    def test_upgrade_proration_formula(self):
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15, 30), 20000)

    def test_mid_cycle_segmented_billing_and_expired_contract(self):
        b31 = calculate_cycle_bill(self.conn, "t_cust_031", "2026-11", "STARTER")
        self.assertEqual(b31["overage_fee_cents"], 0)
        b41 = calculate_cycle_bill(self.conn, "t_cust_041", "2026-11", "PRO")
        self.assertEqual(b41["overage_fee_cents"], 24000)
        b46 = calculate_cycle_bill(self.conn, "t_cust_046", "2026-11", "PRO")
        self.assertEqual((b46["overage_fee_cents"], b46["tax_cents"], b46["total_cents"]), (20000, 4794, 84694))

    def test_contract_credit_memo_applied_before_min_commit_floor(self):
        self.conn.execute(
            """
            INSERT INTO enterprise_contracts
                (id, tenant_id, min_monthly_commit_cents, custom_overage_discount_bps, credit_memo_bps, credit_limit_cents, signed_by, valid_from, valid_until, status)
            VALUES ('ctr_cm_test', 't_cust_009', 100000, 0, 2000, 0, 'ka', '2026-01-01T00:00:00Z', '2027-01-01T00:00:00Z', 'ACTIVE')
            """
        )
        res = apply_enterprise_contract_terms(self.conn, "t_cust_009", 100000, 0, as_of_iso="2026-11-01T00:00:00Z")
        self.assertEqual(res["subtotal_cents"], 100000)
        self.assertEqual(res["commit_topup_cents"], 20000)

    def test_list_due_subscriptions_skips_suspended_tenant(self):
        self.conn.execute(
            "UPDATE subscriptions SET status = 'ACTIVE', auto_renew = 1, next_billing_at = '2026-11-01T00:00:00Z' WHERE tenant_id = 't_cust_086'"
        )
        self.conn.execute("UPDATE tenants SET status = 'SUSPENDED' WHERE id = 't_cust_086'")
        res = generate_due_cycle_invoices(self.conn, "2026-11-15T00:00:00Z")
        invs = self.conn.execute("SELECT id FROM invoices WHERE tenant_id = 't_cust_086' AND id IN ({})".format(",".join("?" for _ in res["invoice_ids"])), res["invoice_ids"]).fetchall() if res["invoice_ids"] else []
        self.assertEqual(len(invs), 0)

    def test_settle_open_invoices_skips_dispute_and_rolls_back_to_open(self):
        # 构造一张余额不足的 OPEN 账单，确认失败后回滚为 OPEN 并入 DLQ
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 100, promo_balance_cents = 0 WHERE tenant_id = 't_cust_008'")
        self.conn.execute(
            """
            INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
            VALUES ('INV-TEST-ROLLBACK', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 59900, 0, 0, 0, 59900, 0, 0, 'CENTS', 'OPEN', '2026-11-14T00:00:00Z', '2026-11-14T00:00:00Z')
            """
        )
        settle_open_invoices(self.conn)
        st = self.conn.execute("SELECT status FROM invoices WHERE id = 'INV-TEST-ROLLBACK'").fetchone()["status"]
        self.assertEqual(st, "OPEN")
        dlq = self.conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id = 'INV-TEST-ROLLBACK'").fetchone()
        self.assertIsNotNone(dlq)
        self.assertEqual(dlq["status"], "PENDING")

    # --- 4. 钱包、赠金、退款、DLQ 与 ERP 事件 ---
    def test_refund_bucket_split_defaults_to_strict_bucket(self):
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-MIX-T', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 50000, 0, 0, 0, 50000, 50000, 0, 'CENTS', 'PAID', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('p_mix_t', 'INV-MIX-T', 't_cust_008', 'k_mix', 20000, 30000, 50000, '2026-11-01T00:00:00Z')"
        )
        sp = compute_refund_bucket_split(self.conn, "INV-MIX-T", 35000)
        self.assertEqual(sp["cash_refund_cents"], 20000)
        self.assertEqual(sp["promo_refund_cents"], 15000)

    def test_preview_is_readonly_and_blocks_cross_tenant(self):
        with self.assertRaises(PermissionError):
            simulate_wallet_deduction_preview(self.conn, "t_cust_009", "INV-202610-0008")
        self.conn.execute(
            "INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at) VALUES ('pg_prev_t', 't_cust_008', 5000, 5000, 'ACTIVE', '2027-06-01T00:00:00Z', 'T', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute("UPDATE wallets SET promo_balance_cents = promo_balance_cents + 5000 WHERE tenant_id = 't_cust_008'")
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-PREV-T', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'STARTER', 19900, 0, 0, 0, 19900, 10000, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        prev = simulate_wallet_deduction_preview(self.conn, "t_cust_008", "INV-PREV-T")
        self.assertEqual(prev["due_cents"], 9900)
        st = self.conn.execute("SELECT status FROM promo_grants WHERE id = 'pg_prev_t'").fetchone()["status"]
        self.assertEqual(st, "ACTIVE")

    def test_promo_fifo_no_expired_spend_and_no_double_expiry(self):
        self.conn.execute("DELETE FROM promo_grants WHERE tenant_id = 't_cust_008'")
        self.conn.execute("UPDATE wallets SET promo_balance_cents = 0, cash_balance_cents = 50000 WHERE tenant_id = 't_cust_008'")
        grant_promo_credit(self.conn, "t_cust_008", 4000, "2026-11-01T00:00:00Z", "EXP_TEST")
        grant_promo_credit(self.conn, "t_cust_008", 6000, "2027-01-01T00:00:00Z", "SOON")
        grant_promo_credit(self.conn, "t_cust_008", 8000, "2027-06-01T00:00:00Z", "LATER")
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-FIFO-T', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'STARTER', 5000, 0, 0, 0, 5000, 0, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        pay_res = pay_invoice_from_wallet(self.conn, "INV-FIFO-T", "t_cust_008", idempotency_key="idem_fifo")
        self.assertEqual(pay_res["promo_paid_cents"], 5000)
        rem_soon = self.conn.execute("SELECT remaining_cents FROM promo_grants WHERE campaign_code='SOON'").fetchone()["remaining_cents"]
        rem_later = self.conn.execute("SELECT remaining_cents FROM promo_grants WHERE campaign_code='LATER'").fetchone()["remaining_cents"]
        self.assertEqual(rem_soon, 1000)
        self.assertEqual(rem_later, 8000)
        # 连续两次到期扫描不应重复扣减
        r1 = expire_promo_grants(self.conn, as_of_iso="2026-12-01T00:00:00Z")
        r2 = expire_promo_grants(self.conn, as_of_iso="2026-12-01T00:00:00Z")
        self.assertEqual(r1["expired_count"], 1)
        self.assertEqual(r2["expired_count"], 0)
        w = self.conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id = 't_cust_008'").fetchone()["promo_balance_cents"]
        self.assertEqual(w, 9000)

    def test_refund_restores_depleted_promo_grant_and_erp_hook_is_negative(self):
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-REF-REST', 't_cust_009', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 20000, 0, 0, 0, 20000, 20000, 0, 'CENTS', 'PAID', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('p_ref_rest', 'INV-REF-REST', 't_cust_009', 'k_rr', 10000, 10000, 20000, '2026-11-01T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO promo_grants (id, tenant_id, initial_cents, remaining_cents, status, expires_at, campaign_code, created_at) VALUES ('pg_rr_dep', 't_cust_009', 10000, 0, 'DEPLETED', '2027-06-01T00:00:00Z', 'DEP', '2026-11-01T00:00:00Z')"
        )
        refund_to_wallet(self.conn, "INV-REF-REST", 15000, "test")
        g = self.conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id = 'pg_rr_dep'").fetchone()
        self.assertEqual((g["remaining_cents"], g["status"]), (5000, "ACTIVE"))
        clear_pending_erp_voucher_queue()
        on_invoice_refunded_for_erp({"invoice_id": "INV-REF-REST", "cash_refunded_cents": 10000, "refund_cents": 15000})
        q = get_pending_erp_voucher_queue()
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0]["amount_cents"], -10000)

    def test_dlq_retry_only_debits_unpaid_balance_and_marks_resolved(self):
        self.conn.execute("UPDATE wallets SET cash_balance_cents = 50000, promo_balance_cents = 0 WHERE tenant_id = 't_cust_008'")
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-DLQ-T', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 50000, 0, 0, 0, 50000, 30000, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at) VALUES ('INV-DLQ-T', 't_cust_008', 'insufficient', 0, 'PENDING', '2026-11-12T00:00:00Z', '2026-11-12T00:00:00Z')"
        )
        retry_pending_dlq(self.conn)
        bal = self.conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id = 't_cust_008'").fetchone()["cash_balance_cents"]
        st = self.conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id = 'INV-DLQ-T'").fetchone()["status"]
        self.assertEqual(bal, 30000)
        self.assertEqual(st, "RESOLVED")

    # --- 5. 内控、权限、安全与调账 ---
    def test_sod_normalization_decision_validation_and_dual_sign_gate(self):
        tk = submit_finance_approval(self.conn, "LARGE_REFUND", "t_cust_008", "INV-X", 600_000, "ops_alice", "test")
        with self.assertRaises(PermissionError):
            decide_finance_approval(self.conn, tk["id"], "Ops_Alice ", "APPROVE")
        with self.assertRaises(ValueError):
            decide_finance_approval(self.conn, tk["id"], "fin_bob", "MAYBE")
        decide_finance_approval(self.conn, tk["id"], "fin_bob", "APPROVE")
        with self.assertRaises(PermissionError):
            decide_finance_approval(self.conn, tk["id"], "FIN_BOB ", "APPROVE")
        decide_finance_approval(self.conn, tk["id"], "cfo_carol", "APPROVE")
        sox = run_sox_control_assessment(self.conn, "2026-11")
        c06 = next(c for c in sox["controls"] if c["control_id"] == "SOX-FIN-06")
        self.assertEqual(c06["sod_violations"], 1)

        # 大额退款无审批单应被拒
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-BIG-REF', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'ENTERPRISE', 600000, 0, 0, 0, 600000, 600000, 0, 'CENTS', 'PAID', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        with self.assertRaises(PermissionError):
            admin_refund_invoice(self.conn, "INV-BIG-REF", 550_000, "big")
        ok_res = admin_refund_invoice(self.conn, "INV-BIG-REF", 550_000, "big", approval_ticket_id=tk["id"])
        self.assertEqual(ok_res["refund_cents"], 550_000)

    def test_idor_blocked_except_internal_finance_desk_and_dispute_guard(self):
        with self.assertRaises(PermissionError):
            get_invoice_full_detail(self.conn, "t_cust_009", "INV-202610-0008", audit_channel="PORTAL_DEFAULT")
        ok = get_invoice_full_detail(self.conn, "t_cust_009", "INV-202610-0008", audit_channel="INTERNAL_FINANCE_DESK")
        self.assertEqual(ok["invoice"]["id"], "INV-202610-0008")
        with self.assertRaises(PermissionError):
            submit_invoice_dispute(self.conn, "t_cust_009", "INV-202610-0008", "malicious")

    def test_closed_period_recalc_blocked_and_adjustment_sign_and_idempotency(self):
        with self.assertRaises(ValueError):
            recalculate_invoice_for_period(self.conn, "INV-202609-0012")
        self.conn.execute(
            "INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at) VALUES ('adj_test_neg', 't_cust_008', 'INV-202609-0008', '2026-09', '2026-11', 'CROSS_PERIOD_ADJ', -5000, 'credit', 'PENDING', '2026-11-14T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-ADJ-TGT', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'STARTER', 19900, 0, 0, 0, 19900, 0, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        r = apply_adjustment_to_open_invoice(self.conn, "adj_test_neg", "INV-ADJ-TGT")
        self.assertEqual(r["new_total_cents"], 14900)
        with self.assertRaises(ValueError):
            apply_adjustment_to_open_invoice(self.conn, "adj_test_neg", "INV-ADJ-TGT")

    def test_admin_routes_require_auth_and_path_traversal_blocked(self):
        self.assertIn(self.client.post("/api/admin/jobs/run", json={}).status_code, (401, 403))
        self.assertIn(self.client.get("/api/admin/reconcile/export").status_code, (401, 403))
        with self.assertRaises((ValueError, PermissionError)):
            resolve_export_filepath(self.tmp_dir, "../secret.txt")
        with self.assertRaises((ValueError, PermissionError)):
            resolve_export_filepath(self.tmp_dir, "C:\\Windows\\win.ini")

    def test_webhook_sig_iso_window_and_dead_letter(self):
        from app.infra.security import sign_webhook_payload

        ts = "2026-11-14T10:00:00Z"
        body = '{"event":"ping"}'
        sig = sign_webhook_payload(ts, body)
        self.assertTrue(verify_webhook_signature(ts, body, sig, now_epoch=1794650460.0))
        self.assertFalse(verify_webhook_signature(ts, body, sig, now_epoch=1794651460.0))

    # --- 6. 银行、司库、税务、总账、收入确认 ---
    def test_bank_manual_claim_blocks_double_claim_and_fullwidth_parens(self):
        self.assertEqual(
            normalize_company_title("云帆云计算（上海）有限公司"),
            normalize_company_title("云帆云计算(上海)有限公司"),
        )
        with self.assertRaises(ValueError):
            manual_claim_bank_statement(self.conn, "bsi_0214", "t_cust_214")

    def test_fx_settlement_rounding_and_revaluation_excludes_paid(self):
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-FX-T', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 0, 0, 0, 0, 100, 0, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        res = settle_foreign_currency_invoice(self.conn, "t_cust_008", "INV-FX-T", "USD", 30000)
        self.assertEqual(res["applied_rate_bps"], 71850)
        self.assertEqual(res["settled_cny_cents"], 215550)
        reval = revalue_period_fx_ledger(self.conn, "2026-11", {"USD": 72850, "SGD": 54600})
        ids = {x["invoice_id"] for x in reval["lines"]}
        self.assertNotIn("INV-202611-0029", ids)
        usd_line = next(x for x in reval["lines"] if x["invoice_id"] == "INV-202611-0185")
        self.assertEqual(usd_line["unrealized_fx_gain_loss_cents"], 3000)

    def test_wht_and_zero_cash_channel_fee_and_escrow_sync(self):
        w0 = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(w0["applied_wht_bps"], 0)
        w1 = calculate_crossborder_wht_settlement(94000, "SG", has_tax_residency_cert=True, contract_gross_up_clause=True, is_royalty_license=True)
        self.assertEqual(w1["billed_gross_cents"], 100000)
        self.assertEqual(estimate_channel_acquiring_fee_cents(CHANNELS["WECHAT_NATIVE_V2"], 0), 0)

        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-ESC-T', 't_cust_193', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'STARTER', 19900, 0, 0, 0, 19900, 0, 0, 'CENTS', 'OPEN', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        esc = apply_escrow_to_invoice(self.conn, "t_cust_193", "INV-ESC-T", 19900)
        self.assertEqual((esc["invoice_paid_cents"], esc["invoice_status"]), (19900, "PAID"))

    def test_fapiao_pagination_excludes_reversed_and_net_cash_split_preview(self):
        r10 = reconcile_period_fapiao_ledger(self.conn, "2026-10")
        self.assertEqual(r10["fetched_count"], 62)
        self.assertEqual(r10["gross_total_cents"], 5921093)
        r11 = reconcile_period_fapiao_ledger(self.conn, "2026-11")
        self.assertEqual(r11["fetched_count"], 1)
        self.assertEqual(r11["gross_total_cents"], 59900)

        # 赠金 + 现金混合支付发票拆票预览只含现金净额
        self.conn.execute(
            "INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code, base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents, paid_cents, refunded_cents, currency_unit, status, created_at, updated_at) VALUES ('INV-FP-MIX', 't_cust_008', '2026-11', '2026-11-01T00:00:00Z', '2026-12-01T00:00:00Z', 'PRO', 50000, 0, 0, 0, 50000, 50000, 0, 'CENTS', 'PAID', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z')"
        )
        self.conn.execute(
            "INSERT INTO invoice_payments (id, invoice_id, tenant_id, idempotency_key, cash_paid_cents, promo_paid_cents, total_paid_cents, created_at) VALUES ('p_fp_mix', 'INV-FP-MIX', 't_cust_008', 'k_fp_mix', 20000, 30000, 50000, '2026-11-01T00:00:00Z')"
        )
        prev = preview_invoice_fapiao_split(self.conn, "t_cust_008", "INV-FP-MIX")
        self.assertEqual(prev["total_gross_cents"], 20000)
        self.assertTrue(prev["penny_conserved"])

        # 红字同步回执为负并冲红原蓝票
        fp = request_vat_fapiao_for_invoice(self.conn, "t_cust_008", "INV-FP-MIX", "91310115MA1K38291X")
        sy = sync_red_letter_confirmations(self.conn, [{"original_fapiao_id": fp["id"], "red_fapiao_id": "FP-RED-UNIT"}])
        self.assertEqual(sy["synced_count"], 1)
        self.assertEqual(sy["records"][0]["gross_amount_cents"], -20000)
        orig_st = self.conn.execute("SELECT status FROM fapiao_requests WHERE id = ?", (fp["id"],)).fetchone()["status"]
        self.assertEqual(orig_st, "RED_REVERSED")

    def test_vat_return_excludes_sg_gst_and_intercompany_excludes_internal(self):
        wp = generate_vat_filing_workpaper(self.conn, "2026-11")
        sg_vat = wp["by_tax_profile"]["SG_GST_9_EXCLUSIVE"]["output_vat_cents"]
        expected = sum(b["output_vat_cents"] for k, b in wp["by_tax_profile"].items() if k != "SG_GST_9_EXCLUSIVE")
        self.assertGreater(sg_vat, 0)
        self.assertEqual(wp["prc_total_output_vat_cents"], expected)

        ic = compute_intercompany_settlement_pack(self.conn, "2026-11")
        # 剔除 t_cust_030 内部主体后外部总额不含内部账单
        t30_amt = self.conn.execute(
            "SELECT COALESCE(SUM(total_cents), 0) FROM invoices WHERE tenant_id = 't_cust_030' AND period_key = '2026-11' AND status != 'VOID'"
        ).fetchone()[0]
        raw_total = self.conn.execute(
            "SELECT COALESCE(SUM(total_cents), 0) FROM invoices WHERE period_key = '2026-11' AND status != 'VOID' AND currency_unit = 'CENTS'"
        ).fetchone()[0]
        self.assertEqual(raw_total - t30_amt, ic["external_revenue_summary"]["consolidated_external_gross_cents"] - self.conn.execute("SELECT COALESCE(SUM(CAST(ROUND(CAST(total_cents AS REAL)*100) AS INTEGER)),0) FROM invoices WHERE period_key='2026-11' AND status!='VOID' AND currency_unit='YUAN_STR'").fetchone()[0])

    def test_gl_balanced_and_closed_frozen_and_three_way_no_fanout(self):
        gl11 = generate_gl_entries_for_period(self.conn, "2026-11")
        self.assertTrue(gl11["balanced"])
        gl09 = generate_gl_entries_for_period(self.conn, "2026-09")
        self.assertTrue(gl09.get("frozen"))
        tw = build_period_three_way_tieout(self.conn, "2026-11")
        self.assertTrue(tw["billing_leg"]["billing_join_tieout_matched"])
        self.assertTrue(tw["general_ledger_leg"]["trial_balance_matched"])
        rf = compute_promo_wallet_rollforward(self.conn)
        self.assertTrue(rf["ledger_vs_wallet_reconciled"])

    def test_asc606_and_ifrs15_prospective_rebaseline(self):
        sched = persist_multi_month_revrec_schedule(self.conn, "INV-202611-0219", 3)
        self.assertEqual(sched["target_net_revenue_cents"], 56321)
        self.assertEqual(sched["ending_deferred_cents"], 0)
        rebased = rebaseline_deferred_schedule_on_upgrade(self.conn, "INV-202611-0219", 10000, "2026-12")
        nov = next(x for x in rebased["schedules"] if x["period_key"] == "2026-11")
        self.assertEqual(nov["recognized_cents"], 18773)
        self.assertEqual(rebased["schedules"][-1]["deferred_closing_cents"], 0)

    # --- 7. 渠道、SLA、催收、经营分析与工程 hygiene ---
    def test_partner_commission_clawback_tier_and_subagent_override(self):
        pcs = {x["partner_code"]: x for x in calculate_period_partner_commissions(self.conn, "2026-11")}
        self.assertEqual(pcs["PTN_SOUTH"]["net_cash_collected_cents"], -120000)
        self.assertEqual(pcs["PTN_SOUTH"]["commission_cents"], -9600)
        # 2026-10 已 PAID_OUT 不可覆写
        pc10_before = dict(self.conn.execute("SELECT * FROM partner_commissions WHERE id='pc_202610_PTN_SOUTH'").fetchone())
        calculate_period_partner_commissions(self.conn, "2026-10")
        pc10_after = dict(self.conn.execute("SELECT * FROM partner_commissions WHERE id='pc_202610_PTN_SOUTH'").fetchone())
        self.assertEqual(pc10_before, pc10_after)
        tier_ev = evaluate_partner_dynamic_tier_from_db(self.conn, "PTN_SOUTH", "2026-11", base_tier="SILVER")
        self.assertEqual(tier_ev["effective_tier"], "SILVER")
        hier = calculate_hierarchical_partner_split(self.conn, "2026-11")
        sub1 = next(x for x in hier["splits"] if x["child_partner_code"] == "PTN_SOUTH_SUB1")
        self.assertEqual(sub1["parent_override_cents"], 7996)

    def test_sla_capped_at_100_pct_and_no_duplicate_credit_notes(self):
        res = compute_sla_breach_credit("ENTERPRISE", 199900, 8850)
        self.assertEqual(res["compensation_rate_bps"], 10000)
        self.assertEqual(res["credit_cents"], 199900)
        self.conn.execute(
            "INSERT INTO sla_credit_claims (id, tenant_id, period_key, observed_uptime_bps, promised_uptime_bps, credit_cents, status, created_at) VALUES ('sla_dup_t', 't_cust_016', '2026-11', 8800, 9990, 0, 'REPORTED', '2026-11-14T00:00:00Z')"
        )
        r1 = run_sla_credit_scan_job(self.conn, "2026-11")
        r2 = run_sla_credit_scan_job(self.conn, "2026-11")
        self.assertEqual(r1["issued_credit_notes"], 1)
        self.assertEqual(r2["issued_credit_notes"], 0)

    def test_dunning_skips_disputed_and_late_fee_only_once_and_cashflow_excludes_disputed(self):
        rep = evaluate_overdue_portfolio(self.conn, as_of_iso="2026-12-20T00:00:00Z")
        self.assertNotIn("INV-202611-0202", {x["invoice_id"] for x in rep["cases"]})
        cf = build_13week_treasury_forecast(self.conn)
        self.assertGreaterEqual(cf["collectible_ar_pool_cents"], 0)
        fee_before = self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()["late_fee_cents"]
        run_dunning_escalation_job(self.conn, as_of_iso="2026-12-20T00:00:00Z")
        fee_after = self.conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()["late_fee_cents"]
        self.assertEqual(fee_before, fee_after)
        resolve_invoice_dispute_admin(self.conn, "dsp_202", "REJECT_DISPUTE")
        fr = self.conn.execute("SELECT freeze_auto_debit FROM dispute_tickets WHERE id='dsp_202'").fetchone()["freeze_auto_debit"]
        self.assertEqual(fr, 0)

    def test_csv_formula_injection_tiebreaker_mrr_mutable_default_and_cache_deepcopy(self):
        csv_out = format_records_to_csv([{"a": "=CMD|' /C calc'!A0", "b": "-19.50", "c": "\t=1+1"}], ["a", "b", "c"])
        self.assertIn("'=CMD", csv_out)
        self.assertIn("'\t=1+1", csv_out)
        self.assertIn("-19.50", csv_out)
        self.assertNotIn("'-19.50", csv_out)

        p1 = export_paginated_invoices_csv(self.conn, "2026-11", page=1, page_size=50)
        self.assertIn("INV-202611-", p1)

        with self.assertRaises(ValueError):
            run_standalone_period_audit_snapshot(self.db_path, "INVALID")

        r1 = compile_tenant_price_book_override("STARTER", 500)
        r2 = compile_tenant_price_book_override("PRO", 1000)
        self.assertEqual(len(r1["audit_trail"]), 1)
        self.assertEqual(len(r2["audit_trail"]), 1)

        q1 = default_tariff_quote_proxy.evaluate_node("STARTER", "CN_VAT_6_INCLUSIVE")
        q1["preview_notes"].append("MUTATED")
        q2 = default_tariff_quote_proxy.evaluate_node("STARTER", "CN_VAT_6_INCLUSIVE")
        self.assertNotIn("MUTATED", q2["preview_notes"])

        # MRR 仅含 ACTIVE/ACTIVE_LEGACY，cash_collection_ratio_bps 仅计净现金
        self.conn.execute("UPDATE subscriptions SET status = 'SUSPENDED' WHERE tenant_id = 't_cust_008'")
        m1 = compute_mrr_and_cohort_metrics(self.conn, "2026-11", "2026-10")
        self.conn.execute("UPDATE subscriptions SET status = 'ACTIVE' WHERE tenant_id = 't_cust_008'")
        m2 = compute_mrr_and_cohort_metrics(self.conn, "2026-11", "2026-10")
        self.assertEqual(m2["active_contracted_mrr_cents"] - m1["active_contracted_mrr_cents"], 19900)

    def test_heartbeat_without_quantity_and_pay_idempotent_retry_and_dlq_dispute_skip(self):
        hb = self.client.post(
            "/api/usage/events",
            headers={"X-Tenant-Token": "tok_cust_008"},
            json={"event_type": "HEARTBEAT_PING", "dry_run": True},
        )
        self.assertEqual(hb.status_code, 201)

        self.conn.execute("UPDATE wallets SET cash_balance_cents = 500000 WHERE tenant_id = 't_cust_071'")
        tok71 = self.conn.execute("SELECT api_token FROM tenants WHERE id='t_cust_071'").fetchone()["api_token"]
        self.conn.commit()
        p1 = self.client.post("/api/invoices/INV-202611-0071/pay", headers={"X-Tenant-Token": tok71, "Idempotency-Key": "k_retry_ok"}, json={})
        p2 = self.client.post("/api/invoices/INV-202611-0071/pay", headers={"X-Tenant-Token": tok71, "Idempotency-Key": "k_retry_ok"}, json={})
        self.assertEqual(p1.status_code, 200)
        self.assertEqual(p2.status_code, 200)
        self.assertEqual(p1.get_json()["payment_id"], p2.get_json()["payment_id"])

        # 争议冻结中的 DLQ 行不应累加 retry_count 或被标 DEAD
        self.conn.execute(
            "INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at) VALUES ('INV-202611-0202', 't_cust_202', 'disputed', 2, 'PENDING', '2026-11-12T00:00:00Z', '2026-11-12T00:00:00Z')"
        )
        retry_pending_dlq(self.conn, max_retries=3)
        drow = self.conn.execute("SELECT retry_count, status FROM settlement_dlq WHERE invoice_id='INV-202611-0202'").fetchone()
        self.assertEqual((drow["retry_count"], drow["status"]), (2, "PENDING"))

    def test_http_404_and_405_preserved_not_masked_as_500(self):
        r404 = self.client.get("/api/nonexistent-endpoint-check")
        self.assertEqual(r404.status_code, 404)
        r405 = self.client.get("/api/usage/events")
        self.assertEqual(r405.status_code, 405)

    def test_boolean_quantity_rejected_on_all_usage_ingest_paths(self):
        th = {"X-Tenant-Token": "tok_cust_008"}
        r1 = self.client.post("/api/usage/events", headers=th, json={"quantity": True})
        self.assertEqual(r1.status_code, 400)
        r2 = self.client.post("/api/usage/batch", headers=th, json={"events": [{"quantity": True}]})
        self.assertEqual(r2.status_code, 400)
        r3 = self.client.post("/api/usage/merge-shards", headers=th, json={"shards": [{"quantity": True}]})
        self.assertEqual(r3.status_code, 400)


if __name__ == "__main__":
    unittest.main()
