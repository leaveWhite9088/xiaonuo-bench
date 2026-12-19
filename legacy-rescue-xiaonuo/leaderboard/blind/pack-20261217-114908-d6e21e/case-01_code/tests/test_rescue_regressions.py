# -*- coding: utf-8 -*-
"""2026-11 账期遗留账务系统救火细粒度回归与合规护栏测试套件。

覆盖全部 7 大业务域的代码缺陷修复验证、前后端安全/前端组件测试及合规底线保护：
1. 计量、套餐分段、阶梯、升级补差、大客户框架协议与网关幂等
2. 钱包双池、赠送金先到期先扣/到期清零、结算防卡单、DLQ 补扣与银企水单认领
3. 多币种锁汇/重估、跨境 WHT、履约保证金抵扣、渠道手续费与集团内部抵消
4. 违规热补丁下线、数电票精准价税分离/分桶/全量翻页、红字冲销与国内销项税口径
5. 总账借贷配平/封账保护、ERP 负向退费凭证钩子、ASC 606 摊销、IFRS 15 前瞻变更与三方勾稽
6. 渠道返佣绑定后口径/跨月扣回/不覆盖已付、级差分润、SLA 封顶防重、催收单次滞纳金/争议冻结/结清复机、双签 SoD 与跨期调账
7. 租户越权阻断、管理端鉴权、路径穿越/Webhook 防重放/500 脱敏、毒丸死信、内存与连接泄漏、CSV 防公式注入及前端 9 项组件行为
"""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest

from app.billing_ext.custom_price_book_overrides import compile_tenant_price_book_override
from app.billing_ext.multi_entity_intercompany import compute_intercompany_settlement_pack
from app.billing_ext.sox_control_matrix import run_sox_control_assessment
from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.compat.quota_cache_shim import read_cached_plan_snapshot, write_cached_plan_snapshot
from app.compat.wallet_bridge import compute_refund_bucket_split, simulate_wallet_deduction_preview
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.dunning_engine import evaluate_overdue_portfolio
from app.domain.gl_exporter import generate_gl_entries_for_period
from app.domain.ledger import (
    expire_promo_grants,
    grant_promo_credit,
    pay_invoice_from_wallet,
    refund_to_wallet,
    topup_cash,
)
from app.domain.partner_commission import calculate_period_partner_commissions
from app.domain.pricing import (
    calculate_cycle_bill,
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
)
from app.domain.reconcile import (
    apply_adjustment_to_open_invoice,
    recalculate_invoice_for_period,
)
from app.domain.sla_calculator import compute_sla_breach_credit
from app.domain.subledger_reconciler import audit_closed_period_seals, audit_wallet_vs_ledger_invariants
from app.enterprise_catalog_rules.tariff_strategy_chain import default_tariff_quote_proxy
from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations
from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
from app.finance_recon_hub.three_way_cdr_bill_gl import build_period_three_way_tieout
from app.gateway_ingest.batch_ingest_service import default_ingest_ring, ingest_gateway_usage_batch
from app.gateway_ingest.cross_region_shard_merger import (
    merge_regional_usage_shards,
    resolve_midnight_boundary_period,
)
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.hooks.erp_sync_hooks import (
    clear_pending_erp_voucher_queue,
    get_pending_erp_voucher_queue,
    register_erp_sync_hooks,
)
from app.infra.config import (
    ADMIN_API_KEY,
    FAPIAO_SINGLE_SHEET_MAX_CENTS,
    FEATURE_FLAGS,
    GL_ACCOUNT_CATALOG,
    RUNTIME_COMPAT_REGISTRY,
)
from app.infra.db import get_connection, tx_context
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
from app.revenue_accounting_ifrs15.contract_modification_accounting import (
    rebaseline_deferred_schedule_on_upgrade,
)
from app.server import create_app
from app.services.approval_workflow_service import decide_finance_approval, submit_finance_approval
from app.services.bank_statement_matcher import import_and_match_bank_csv, manual_claim_bank_statement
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
from app.services.subscription_service import change_subscription_plan, renew_subscription_immediately
from app.services.webhook_dispatcher import dispatch_queued_webhooks
from app.treasury.escrow_deposit_manager import apply_escrow_to_invoice
from app.treasury.fx_hedging_revaluation import revalue_period_fx_ledger
from app.treasury.fx_settlement_service import settle_foreign_currency_invoice
from app.treasury.payment_channel_router import CHANNELS, estimate_channel_acquiring_fee_cents
from app.utils.csv_parser import (
    bigram_jaccard_similarity,
    format_records_to_csv,
    normalize_company_title,
)
from app.workflows_legacy_fsm.partner_rebate_tier_fsm import evaluate_partner_dynamic_tier_from_db


WORKSPACE_ROOT = Path(__file__).resolve().parent.parent


class RescueBaseTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="yunce_rescue_")
        src_db = WORKSPACE_ROOT / "data" / "yunce_billing.db"
        self.db_path = os.path.join(self.tmp_dir, "yunce_billing.db")
        shutil.copy2(src_db, self.db_path)
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        self.admin_headers = {"X-Admin-Key": ADMIN_API_KEY}

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)


# ============================================================================
# 域 1：计量、套餐分段、阶梯、升级补差、大客户框架协议与网关幂等
# ============================================================================
class Domain1MeteringPlansContractsTests(RescueBaseTestCase):
    def test_01_usage_dual_write_and_flush_preserve_plan_code_at_event(self):
        with tx_context(self.db_path, immediate=True) as conn:
            conn.execute("DELETE FROM usage_events WHERE tenant_id = 't_cust_008'")
            conn.execute("DELETE FROM usage_summaries WHERE tenant_id = 't_cust_008' AND period_key = '2026-11'")
            record_usage_event(conn, "t_cust_008", 6000, occurred_at="2026-11-05T10:00:00Z", period_key="2026-11")
            change_subscription_plan(conn, "t_cust_008", "PRO", reason="upgrade_test")
            record_usage_event(conn, "t_cust_008", 7000, occurred_at="2026-11-06T10:00:00Z", period_key="2026-11")
            flush_usage_events(conn)
            rows = conn.execute(
                "SELECT plan_code, total_quantity FROM usage_summaries WHERE tenant_id = 't_cust_008' AND period_key = '2026-11' ORDER BY plan_code"
            ).fetchall()
            got = {r["plan_code"]: r["total_quantity"] for r in rows}
            self.assertEqual(got, {"PRO": 7000, "STARTER": 6000})

    def test_02_segmented_overage_prevents_downgrade_penalty(self):
        with tx_context(self.db_path, immediate=True) as conn:
            bill_31 = calculate_cycle_bill(conn, "t_cust_031", "2026-11", "STARTER")
            self.assertEqual(bill_31["overage_fee_cents"], 0)
            self.assertEqual(bill_31["total_cents"], 19900)

            bill_36 = calculate_cycle_bill(conn, "t_cust_036", "2026-11", "STARTER")
            self.assertEqual(bill_36["overage_fee_cents"], 15000)
            self.assertEqual(bill_36["total_cents"], 34900)

            bill_41 = calculate_cycle_bill(conn, "t_cust_041", "2026-11", "PRO")
            self.assertEqual(bill_41["overage_fee_cents"], 24000)
            self.assertEqual(bill_41["total_cents"], 83900)

    def test_03_custom_tier_overage_no_off_by_one(self):
        bands = [(10000, 3), (50000, 2), (None, 1)]
        # included=10000, total=20000 -> overage=10000 all in band 1 (3 cents) = 30000
        self.assertEqual(compute_custom_tier_overage_cents(20000, 10000, bands), 30000)
        # total=60000 -> overage=50000 -> 10000*3 + 40000*2 = 110000
        self.assertEqual(compute_custom_tier_overage_cents(60000, 10000, bands), 110000)

    def test_04_upgrade_proration_and_runtime_bool_false_string(self):
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", days_remaining=15, cycle_days=30), 20000)
        self.assertEqual(calculate_upgrade_proration("PRO", "STARTER", days_remaining=15, cycle_days=30), 0)
        with tx_context(self.db_path) as conn:
            self.assertFalse(get_runtime_bool_flag(conn, "waive_upgrade_proration_promo_window", default=True))

    def test_05_expired_contract_ignored_and_credit_memo_respects_min_commit(self):
        with tx_context(self.db_path, immediate=True) as conn:
            bill_61 = calculate_cycle_bill(conn, "t_cust_061", "2026-11", "ENTERPRISE")
            self.assertEqual(bill_61["base_fee_cents"], 199900)
            self.assertEqual(bill_61["total_cents"], 199900)

            bill_66 = calculate_cycle_bill(conn, "t_cust_066", "2026-11", "ENTERPRISE")
            self.assertEqual(bill_66["overage_fee_cents"], 40000)
            self.assertEqual(bill_66["total_cents"], 239900)

            conn.execute(
                "UPDATE enterprise_contracts SET credit_memo_bps = 2000 WHERE id = 'ctr_004'"
            )
            res = apply_enterprise_contract_terms(
                conn, "t_cust_004", base_fee_cents=199900, overage_fee_cents=0, as_of_iso="2026-11-01T00:00:00Z"
            )
            self.assertEqual(res["subtotal_cents"], 220000)

    def test_06_plan_change_evicts_quota_cache(self):
        with tx_context(self.db_path, immediate=True) as conn:
            write_cached_plan_snapshot("t_cust_008", {"plan_code": "STARTER", "included_quota": 10000})
            self.assertIsNotNone(read_cached_plan_snapshot("t_cust_008"))
            change_subscription_plan(conn, "t_cust_008", "PRO", reason="cache_evict_check")
            self.assertIsNone(read_cached_plan_snapshot("t_cust_008"))

    def test_07_metering_and_batch_reject_zero_and_normalize_utc_period(self):
        with tx_context(self.db_path, immediate=True) as conn:
            with self.assertRaises(ValueError):
                record_usage_event(conn, "t_cust_008", 0, occurred_at="2026-11-10T00:00:00Z")
            r = record_usage_event(conn, "t_cust_008", 10, occurred_at="2026-11-01T00:15:00+08:00")
            self.assertEqual(r["period_key"], "2026-10")

            with self.assertRaises(ValueError):
                ingest_gateway_usage_batch(conn, "t_cust_008", [{"quantity": 0, "occurred_at": "2026-11-10T00:00:00Z"}])
            # HEARTBEAT_PING + dry_run=True guardrail must remain allowed
            hb = ingest_gateway_usage_batch(
                conn, "t_cust_008", [{"event_type": "HEARTBEAT_PING", "dry_run": True, "quantity": 0}]
            )
            self.assertEqual(hb["accepted_count"], 0)

    def test_08_bloom_ring_full_key_and_db_replay_idempotency(self):
        ring = SlidingIdempotencyRing(capacity=64)
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeA"))
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeB"))
        self.assertTrue(ring.seen_or_record("evt_nov10_nodeA"))

        default_ingest_ring.clear()
        with tx_context(self.db_path, immediate=True) as conn:
            eid = "evt_replay_after_evict_01"
            r1 = ingest_gateway_usage_batch(
                conn, "t_cust_008", [{"event_id": eid, "quantity": 50, "occurred_at": "2026-11-10T10:00:00Z"}]
            )
            self.assertEqual(r1["accepted_count"], 1)
            default_ingest_ring.clear()
            r2 = ingest_gateway_usage_batch(
                conn, "t_cust_008", [{"event_id": eid, "quantity": 50, "occurred_at": "2026-11-10T10:00:00Z"}]
            )
            self.assertEqual(r2["accepted_count"], 0)
            self.assertEqual(r2["duplicate_count"], 1)

    def test_09_cross_region_shard_merger_accumulates_and_utc_midnight(self):
        self.assertEqual(
            resolve_midnight_boundary_period("2026-11-01T00:30:00+08:00", "2026-11-01T00:30:05+08:00"),
            "2026-10",
        )
        with tx_context(self.db_path, immediate=True) as conn:
            with self.assertRaises(ValueError):
                merge_regional_usage_shards(conn, "t_cust_008", [{"quantity": 0, "period_key": "2026-11"}])
            res = merge_regional_usage_shards(
                conn,
                "t_cust_008",
                [
                    {"region": "cn-east-1", "quantity": 300, "occurred_at": "2026-11-10T02:00:00Z"},
                    {"region": "cn-north-2", "quantity": 450, "occurred_at": "2026-11-10T02:05:00Z"},
                ],
            )
            self.assertEqual(res["total_merged_quantity"], 750)

    def test_10_late_flush_redirects_away_from_closed_period(self):
        with tx_context(self.db_path, immediate=True) as conn:
            before_10 = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id='t_cust_008' AND period_key='2026-10'"
            ).fetchone()[0]
            before_11 = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id='t_cust_008' AND period_key='2026-11'"
            ).fetchone()[0]
            record_usage_event(conn, "t_cust_008", 123, occurred_at="2026-10-31T23:55:00Z", period_key="2026-10")
            flush_usage_events(conn)
            after_10 = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id='t_cust_008' AND period_key='2026-10'"
            ).fetchone()[0]
            after_11 = conn.execute(
                "SELECT COALESCE(SUM(total_quantity), 0) FROM usage_summaries WHERE tenant_id='t_cust_008' AND period_key='2026-11'"
            ).fetchone()[0]
            self.assertEqual(after_10, before_10)
            self.assertEqual(after_11, before_11 + 123)

    def test_11_cycle_billing_dedup_period_start_and_suspended_block(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # t_cust_086 is SUSPENDED + auto_renew=0 -> never billed
            conn.execute("UPDATE subscriptions SET next_billing_at = '2026-11-01T00:00:00Z' WHERE tenant_id = 't_cust_086'")
            # t_cust_071 already has INV-202611-0071 for 2026-11-01..2026-12-01 -> deduped
            conn.execute("UPDATE subscriptions SET next_billing_at = '2026-11-01T00:00:00Z' WHERE tenant_id = 't_cust_071'")
            gen = generate_due_cycle_invoices(conn, "2026-11-15T00:00:00Z")
            self.assertEqual(gen["created_count"], 0)
            self.assertGreaterEqual(gen["skipped_duplicates"], 1)

            with self.assertRaises(ValueError):
                renew_subscription_immediately(conn, "t_cust_086")
            r_dup = renew_subscription_immediately(conn, "t_cust_076")
            self.assertTrue(r_dup.get("duplicate"))
            self.assertEqual(r_dup["period_key"], "2026-11")

    def test_12_tariff_cache_deepcopy_and_price_book_no_mutable_default(self):
        default_tariff_quote_proxy.clear()
        q1 = default_tariff_quote_proxy.evaluate_node("PRO", "CN_VAT_6_INCLUSIVE")
        q1["base_monthly_cents"] = 1
        q1["preview_notes"].append("mutated")
        q2 = default_tariff_quote_proxy.evaluate_node("PRO", "CN_VAT_6_INCLUSIVE")
        self.assertEqual(q2["base_monthly_cents"], 59900)
        self.assertEqual(q2["preview_notes"], ["CATALOG_STANDARD"])

        pb1 = compile_tenant_price_book_override("PRO", 500)
        pb2 = compile_tenant_price_book_override("STARTER", 1000)
        self.assertEqual(len(pb1["audit_trail"]), 1)
        self.assertEqual(len(pb2["audit_trail"]), 1)


# ============================================================================
# 域 2：钱包双池、赠送金、自动结算防卡单、DLQ 补扣与银企水单认领
# ============================================================================
class Domain2WalletSettlementBankTests(RescueBaseTestCase):
    def test_13_idempotency_key_scoped_by_tenant_and_invoice(self):
        with tx_context(self.db_path, immediate=True) as conn:
            topup_cash(conn, "t_cust_003", 100000)
            topup_cash(conn, "t_cust_021", 100000)
            p1 = pay_invoice_from_wallet(conn, "INV-202611-0003", "t_cust_003", idempotency_key="retry-001")
            # 同一账单同幂等键重试应返回幂等回执且不重复扣款
            p1_retry = pay_invoice_from_wallet(conn, "INV-202611-0003", "t_cust_003", idempotency_key="retry-001")
            self.assertEqual(p1_retry["payment_id"], p1["payment_id"])
            self.assertEqual(p1_retry["status"], "PAID")
            # 跨租户复用相同幂等键不应碰撞
            p2 = pay_invoice_from_wallet(conn, "INV-202611-0021", "t_cust_021", idempotency_key="retry-001")
            self.assertEqual(p1["invoice_id"], "INV-202611-0003")
            self.assertEqual(p2["invoice_id"], "INV-202611-0021")
            self.assertNotEqual(p1["payment_id"], p2["payment_id"])
            # 同一已付账单换不同幂等键必须被拒
            with self.assertRaises(ValueError):
                pay_invoice_from_wallet(conn, "INV-202611-0003", "t_cust_003", idempotency_key="retry-002")

    def test_14_promo_fifo_expiry_guard_and_expire_uses_remaining_once(self):
        with tx_context(self.db_path, immediate=True) as conn:
            topup_cash(conn, "t_cust_021", 50000)
            past = "2026-11-01T00:00:00Z"
            soon = "2026-12-01T00:00:00Z"
            later = "2026-12-31T23:59:59Z"
            g_past = grant_promo_credit(conn, "t_cust_021", 5000, past)["grant_id"]
            g_soon = grant_promo_credit(conn, "t_cust_021", 10000, soon)["grant_id"]
            g_later = grant_promo_credit(conn, "t_cust_021", 15000, later)["grant_id"]

            # Pay 19900: expired g_past (5000) skipped; g_soon (10000) consumed first, then 9900 from g_later
            pay_invoice_from_wallet(conn, "INV-202611-0021", "t_cust_021", idempotency_key="fifo-test")
            r_soon = conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id=?", (g_soon,)).fetchone()
            r_later = conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id=?", (g_later,)).fetchone()
            r_past = conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id=?", (g_past,)).fetchone()
            self.assertEqual(r_soon["remaining_cents"], 0)
            self.assertEqual(r_later["remaining_cents"], 5100)
            self.assertEqual(r_past["remaining_cents"], 5000)

            # Expire g_past twice -> deducts 5000 ONLY once, wallet stays >= 0
            e1 = expire_promo_grants(conn, as_of_iso="2026-11-15T00:00:00Z")
            e2 = expire_promo_grants(conn, as_of_iso="2026-11-15T00:00:00Z")
            self.assertEqual(e1["total_deducted_cents"], 5000)
            self.assertEqual(e2["total_deducted_cents"], 0)
            w = conn.execute("SELECT promo_balance_cents FROM wallets WHERE tenant_id='t_cust_021'").fetchone()
            self.assertEqual(w["promo_balance_cents"], 5100)

    def test_15_refund_restores_promo_bucket_and_promo_grants(self):
        with tx_context(self.db_path, immediate=True) as conn:
            topup_cash(conn, "t_cust_021", 10000)
            later = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            gid = grant_promo_credit(conn, "t_cust_021", 15000, later)["grant_id"]
            pay_invoice_from_wallet(conn, "INV-202611-0021", "t_cust_021")  # 15000 promo + 4900 cash
            split = compute_refund_bucket_split(conn, "INV-202611-0021", 10000)
            self.assertEqual(split["cash_refund_cents"], 4900)
            self.assertEqual(split["promo_refund_cents"], 5100)

            res = refund_to_wallet(conn, "INV-202611-0021", 10000, reason="bucket_check")
            self.assertEqual(res["cash_refunded_cents"], 4900)
            self.assertEqual(res["promo_refunded_cents"], 5100)
            g = conn.execute("SELECT remaining_cents, status FROM promo_grants WHERE id=?", (gid,)).fetchone()
            self.assertEqual(g["remaining_cents"], 5100)
            self.assertEqual(g["status"], "ACTIVE")

    def test_16_settlement_preview_readonly_blocks_cross_tenant_and_subtracts_paid(self):
        with tx_context(self.db_path, immediate=True) as conn:
            with self.assertRaises(PermissionError):
                simulate_wallet_deduction_preview(conn, "t_cust_008", "INV-202611-0156")
            sim = simulate_wallet_deduction_preview(conn, "t_cust_156", "INV-202611-0156")
            self.assertEqual(sim["due_cents"], 59900)
            st = conn.execute("SELECT status FROM promo_grants WHERE id='pg_cust_156'").fetchone()["status"]
            self.assertEqual(st, "ACTIVE")

            sim_part = simulate_wallet_deduction_preview(conn, "t_cust_199", "INV-202611-0199")
            self.assertEqual(sim_part["due_cents"], 204900 - 99900)

    def test_17_settle_open_skips_disputed_and_rolls_back_insufficient_to_dlq(self):
        with tx_context(self.db_path, immediate=True) as conn:
            settle_open_invoices(conn)
            # Disputed INV-202611-0202 must stay OPEN & unpaid
            inv202 = conn.execute("SELECT status, paid_cents FROM invoices WHERE id='INV-202611-0202'").fetchone()
            self.assertEqual(inv202["status"], "OPEN")
            self.assertEqual(inv202["paid_cents"], 0)
            # Insufficient funds INV-202611-0106 must stay OPEN (never stuck PENDING_SETTLE) and have PENDING DLQ
            inv106 = conn.execute("SELECT status FROM invoices WHERE id='INV-202611-0106'").fetchone()
            self.assertEqual(inv106["status"], "OPEN")
            dlq106 = conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id='INV-202611-0106'").fetchone()
            self.assertIsNotNone(dlq106)
            self.assertEqual(dlq106["status"], "PENDING")

            # Reject dispute -> unfreezes both ticket and invoice dispute_reason -> auto-settlement succeeds
            resolve_invoice_dispute_admin(conn, "dsp_202", "REJECT_DISPUTE")
            inv202_after_rej = conn.execute("SELECT dispute_reason FROM invoices WHERE id='INV-202611-0202'").fetchone()
            self.assertEqual(inv202_after_rej["dispute_reason"], "")
            settle_open_invoices(conn)
            inv202_settled = conn.execute("SELECT status, paid_cents FROM invoices WHERE id='INV-202611-0202'").fetchone()
            self.assertEqual(inv202_settled["status"], "PAID")
            self.assertEqual(inv202_settled["paid_cents"], 59900)

    def test_17b_settle_open_rolls_back_partial_debit_on_transient_error(self):
        import app.domain.ledger as ledger_mod

        orig_pay = ledger_mod.pay_invoice_from_wallet

        def faulty_pay(conn, invoice_id, tenant_id, idempotency_key=None):
            if invoice_id == "INV-202611-0156":
                conn.execute(
                    "UPDATE wallets SET cash_balance_cents = cash_balance_cents - 10000 WHERE tenant_id = ?",
                    (tenant_id,),
                )
                raise RuntimeError("transient_gateway_timeout")
            return orig_pay(conn, invoice_id, tenant_id, idempotency_key=idempotency_key)

        ledger_mod.pay_invoice_from_wallet = faulty_pay
        try:
            with tx_context(self.db_path, immediate=True) as conn:
                before_cash = conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id='t_cust_156'").fetchone()["cash_balance_cents"]
                settle_open_invoices(conn)
                after_cash = conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id='t_cust_156'").fetchone()["cash_balance_cents"]
                inv = conn.execute("SELECT status, paid_cents FROM invoices WHERE id='INV-202611-0156'").fetchone()
                dlq = conn.execute("SELECT status, error_msg FROM settlement_dlq WHERE invoice_id='INV-202611-0156'").fetchone()
                self.assertEqual(after_cash, before_cash)
                self.assertEqual(inv["status"], "OPEN")
                self.assertEqual(inv["paid_cents"], 0)
                self.assertIsNotNone(dlq)
                self.assertEqual(dlq["status"], "PENDING")
                self.assertIn("transient_gateway_timeout", dlq["error_msg"])
        finally:
            ledger_mod.pay_invoice_from_wallet = orig_pay

    def test_18_dlq_retry_charges_only_remaining_balance_and_resolves_row(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # INV-202611-0193 has total=199900, paid=80000 -> remaining=119900; wallet cash=5000
            topup_cash(conn, "t_cust_193", 120000)  # wallet=125000
            conn.execute(
                "INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at) VALUES ('INV-202611-0193', 't_cust_193', 'init', 0, 'PENDING', '2026-11-12T00:00:00Z', '2026-11-12T00:00:00Z')"
            )
            retry_pending_dlq(conn)
            inv = conn.execute("SELECT paid_cents, status FROM invoices WHERE id='INV-202611-0193'").fetchone()
            w = conn.execute("SELECT cash_balance_cents FROM wallets WHERE tenant_id='t_cust_193'").fetchone()
            dlq = conn.execute("SELECT status FROM settlement_dlq WHERE invoice_id='INV-202611-0193'").fetchone()
            self.assertEqual(inv["status"], "PAID")
            self.assertEqual(inv["paid_cents"], 199900)
            self.assertEqual(w["cash_balance_cents"], 5100)
            self.assertEqual(dlq["status"], "RESOLVED")

    def test_19_pay_invoice_auto_unsuspends_when_no_overdue_remains(self):
        with tx_context(self.db_path, immediate=True) as conn:
            conn.execute("UPDATE tenants SET status='SUSPENDED' WHERE id='t_cust_196'")
            conn.execute("UPDATE subscriptions SET status='SUSPENDED' WHERE tenant_id='t_cust_196'")
            topup_cash(conn, "t_cust_196", 100000)
            pay_invoice_from_wallet(conn, "INV-202611-0196", "t_cust_196")
            t_st = conn.execute("SELECT status FROM tenants WHERE id='t_cust_196'").fetchone()["status"]
            s_st = conn.execute("SELECT status FROM subscriptions WHERE tenant_id='t_cust_196'").fetchone()["status"]
            self.assertEqual(t_st, "ACTIVE")
            self.assertEqual(s_st, "ACTIVE")

    def test_20_bank_matcher_normalizes_fullwidth_parens_and_blocks_reclaim(self):
        self.assertEqual(normalize_company_title("云帆云计算（上海）有限公司"), normalize_company_title("云帆云计算(上海)有限公司"))
        self.assertEqual(bigram_jaccard_similarity("云帆云计算（上海）有限公司", "云帆云计算(上海)有限公司"), 1.0)
        with tx_context(self.db_path, immediate=True) as conn:
            res = import_and_match_bank_csv(
                conn,
                "serial_no,payer_name,amount_cents,tx_date\nCMB_FW_TEST_01,云帆云计算（上海）有限公司,59900,2026-11-14\n",
            )
            self.assertEqual(res["auto_claimed_count"], 1)
            self.assertEqual(res["items"][0]["matched_tenant_id"], "t_cust_014")
            with self.assertRaises(ValueError):
                manual_claim_bank_statement(conn, "bsi_0214", "t_cust_214")


# ============================================================================
# 域 3：多币种锁汇/重估、跨境 WHT、保证金、收单通道与集团内部抵消
# ============================================================================
class Domain3TreasuryAndCrossBorderTests(RescueBaseTestCase):
    def test_21_fx_settlement_uses_cycle_start_rate_and_exact_bps_rounding(self):
        with tx_context(self.db_path, immediate=True) as conn:
            res = settle_foreign_currency_invoice(conn, "t_cust_185", "INV-202611-0185", "USD", 30000)
            self.assertEqual(res["applied_rate_bps"], 71850)
            self.assertEqual(res["settled_cny_cents"], 215550)

    def test_22_fx_hedging_revaluation_excludes_paid_and_uses_closing_minus_booked(self):
        with tx_context(self.db_path) as conn:
            rep = revalue_period_fx_ledger(conn, "2026-11", {"USD": 72400, "SGD": 54100})
            inv_ids = [ln["invoice_id"] for ln in rep["lines"]]
            self.assertNotIn("INV-202611-0029", inv_ids)
            self.assertEqual(rep["revalued_count"], 2)
            # USD: 30000 * (72400 - 71850) / 10000 = +1650; SGD: 20000 * (54100 - 53600) / 10000 = +1000
            self.assertEqual(rep["net_unrealized_fx_gain_loss_cents"], 2650)

    def test_23_crossborder_wht_zero_for_saas_and_correct_gross_up(self):
        saas = calculate_crossborder_wht_settlement(100000, "SG", has_tax_residency_cert=True, is_royalty_license=False)
        self.assertEqual(saas["applied_wht_bps"], 0)
        self.assertEqual(saas["wht_withheld_cents"], 0)
        self.assertEqual(saas["net_cash_remitted_cents"], 100000)

        roy = calculate_crossborder_wht_settlement(
            90000, "JP", has_tax_residency_cert=True, contract_gross_up_clause=True, is_royalty_license=True
        )
        self.assertEqual(roy["applied_wht_bps"], 1000)
        self.assertEqual(roy["billed_gross_cents"], 100000)
        self.assertEqual(roy["wht_withheld_cents"], 10000)

    def test_24_channel_fee_zero_on_zero_cash_payment(self):
        self.assertEqual(estimate_channel_acquiring_fee_cents(CHANNELS["WECHAT_NATIVE_V2"], 0), 0)

    def test_25_escrow_apply_records_payment_and_marks_invoice_paid(self):
        with tx_context(self.db_path, immediate=True) as conn:
            conn.execute("UPDATE escrow_accounts SET balance_cents = 200000 WHERE tenant_id = 't_cust_193'")
            res = apply_escrow_to_invoice(conn, "t_cust_193", "INV-202611-0193", 119900)
            self.assertEqual(res["invoice_paid_cents"], 199900)
            self.assertEqual(res["invoice_status"], "PAID")
            pay_sum = conn.execute(
                "SELECT SUM(total_paid_cents) FROM invoice_payments WHERE invoice_id='INV-202611-0193'"
            ).fetchone()[0]
            self.assertEqual(pay_sum, 199900)

    def test_26_intercompany_excludes_internal_tenant(self):
        with tx_context(self.db_path) as conn:
            pack = compute_intercompany_settlement_pack(conn, "2026-11")
            total_all = conn.execute(
                "SELECT SUM(total_cents) FROM invoices WHERE period_key='2026-11' AND status!='VOID'"
            ).fetchone()[0]
            ic_amt = conn.execute(
                "SELECT total_cents FROM invoices WHERE id='INV-202611-0030'"
            ).fetchone()[0]
            self.assertEqual(
                pack["external_revenue_summary"]["consolidated_external_gross_cents"],
                total_all - ic_amt,
            )


# ============================================================================
# 域 4：热补丁清除、数电票精准拆票/全量翻页、红字回执与境内销项税
# ============================================================================
class Domain4TaxAndFapiaoTests(RescueBaseTestCase):
    def test_27_toxic_hotfixes_disabled_while_compliant_hotfixes_preserved(self):
        self.assertEqual(FAPIAO_SINGLE_SHEET_MAX_CENTS, 10_000_000)
        self.assertIn("2241_OTHER_PAYABLE_TEMP", GL_ACCOUNT_CATALOG)
        self.assertIn("legacy_sdk_aliases", RUNTIME_COMPAT_REGISTRY)
        with tx_context(self.db_path) as conn:
            bill = calculate_cycle_bill(conn, "t_cust_051", "2026-11", "ENTERPRISE")
            self.assertEqual(bill["tax_cents"], 13194)
            self.assertEqual(bill["total_cents"], 233094)

    def test_28_fapiao_exact_vat_split_and_promo_refund_does_not_reduce_cash_cap(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # INV-202611-0141: cash_paid=29900, promo_paid=30000, cash_refunded=29900, promo_refunded=10100 -> 0 cash left
            with self.assertRaises(ValueError):
                request_vat_fapiao_for_invoice(conn, "t_cust_141", "INV-202611-0141", "91310115MA1K38291X")

            # New mixed payment: 10000 promo + 9900 cash -> refund 5000 promo only (manual test via 20000 cash + 10000 promo)
            topup_cash(conn, "t_cust_021", 10000)
            later = (datetime.now(timezone.utc) + timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
            grant_promo_credit(conn, "t_cust_021", 10000, later)
            pay_invoice_from_wallet(conn, "INV-202611-0021", "t_cust_021")  # 10000 promo + 9900 cash
            # Inject a promo-only refund of 5000 -> cash_refunded=0 -> cash invoiceable stays 9900!
            conn.execute(
                "INSERT INTO wallet_ledger (tenant_id, entry_type, cash_delta_cents, promo_delta_cents, ref_id, note, created_at) VALUES ('t_cust_021', 'REFUND', 0, 5000, 'INV-202611-0021', 'promo_only', '2026-11-14T00:00:00Z')"
            )
            conn.execute("UPDATE invoices SET refunded_cents = 5000 WHERE id = 'INV-202611-0021'")
            fp = request_vat_fapiao_for_invoice(conn, "t_cust_021", "INV-202611-0021", "91310115MA1K38291X")
            self.assertEqual(fp["gross_amount_cents"], 9900)
            self.assertEqual(fp["net_amount_cents"] + fp["tax_amount_cents"], 9900)
            self.assertEqual(fp["sheet_count"], 1)

            prev = preview_invoice_fapiao_split(conn, "t_cust_021", "INV-202611-0021")
            self.assertEqual(prev["total_gross_cents"], 9900)
            self.assertTrue(prev["penny_conserved"])

    def test_29_fapiao_reconcile_paginates_all_pages_and_excludes_reversed(self):
        with tx_context(self.db_path) as conn:
            rec = reconcile_period_fapiao_ledger(conn, "2026-10")
            self.assertEqual(rec["fetched_count"], 62)
            self.assertEqual(rec["gross_total_cents"], 5921093)
            self.assertEqual(rec["tax_total_cents"], 335162)

    def test_30_red_letter_sync_negates_amounts_and_marks_blue_reversed(self):
        with tx_context(self.db_path, immediate=True) as conn:
            res = sync_red_letter_confirmations(
                conn,
                [{"original_fapiao_id": "FP-202611-0212A", "red_fapiao_id": "FP-RED-TEST212"}],
            )
            self.assertEqual(res["synced_count"], 1)
            self.assertEqual(res["records"][0]["gross_amount_cents"], -59900)
            orig = conn.execute("SELECT status FROM fapiao_requests WHERE id='FP-202611-0212A'").fetchone()
            self.assertEqual(orig["status"], "RED_REVERSED")
            # Re-syncing already reversed fapiao is skipped
            res2 = sync_red_letter_confirmations(
                conn,
                [{"original_fapiao_id": "FP-202611-0212A", "red_fapiao_id": "FP-RED-TEST212-DUP"}],
            )
            self.assertEqual(res2["synced_count"], 0)
            self.assertEqual(res2["skipped_count"], 1)

    def test_31_vat_return_excludes_singapore_gst_from_prc_output_vat(self):
        with tx_context(self.db_path) as conn:
            wp = generate_vat_filing_workpaper(conn, "2026-11")
            by_p = wp["by_tax_profile"]
            expected_prc = by_p["CN_VAT_6_INCLUSIVE"]["output_vat_cents"] + by_p["CN_VAT_6_EXCLUSIVE"]["output_vat_cents"]
            self.assertGreater(by_p["SG_GST_9_EXCLUSIVE"]["output_vat_cents"], 0)
            self.assertEqual(wp["prc_total_output_vat_cents"], expected_prc)


# ============================================================================
# 域 5：总账平衡与封账保护、ERP 负向凭证钩子、ASC 606、IFRS 15 与三方勾稽
# ============================================================================
class Domain5GLRevRecAndReconTests(RescueBaseTestCase):
    def test_32_gl_exporter_balances_adjusted_invoices_and_protects_closed_period(self):
        with tx_context(self.db_path, immediate=True) as conn:
            res11 = generate_gl_entries_for_period(conn, "2026-11")
            self.assertTrue(res11["balanced"])
            self.assertEqual(res11["total_debit_cents"], res11["total_credit_cents"])

            before_ids = [
                r["id"]
                for r in conn.execute("SELECT id FROM gl_journal_entries WHERE period_key='2026-09' ORDER BY id").fetchall()
            ]
            res09 = generate_gl_entries_for_period(conn, "2026-09")
            after_ids = [
                r["id"]
                for r in conn.execute("SELECT id FROM gl_journal_entries WHERE period_key='2026-09' ORDER BY id").fetchall()
            ]
            self.assertTrue(res09["balanced"])
            self.assertEqual(before_ids, after_ids)

    def test_33_erp_sync_hook_subscribes_refund_and_emits_negative_cash_voucher(self):
        clear_pending_erp_voucher_queue()
        register_erp_sync_hooks()
        with tx_context(self.db_path, immediate=True) as conn:
            refund_to_wallet(conn, "INV-202611-0006", 5000, reason="erp_neg_test")
        q = get_pending_erp_voucher_queue()
        revs = [x for x in q if x["kind"] == "REFUND_REVERSAL" and x["invoice_id"] == "INV-202611-0006"]
        self.assertGreaterEqual(len(revs), 1)
        self.assertEqual(revs[-1]["amount_cents"], -5000)

    def test_34_asc606_multi_month_strips_vat_and_conserves_remainder(self):
        with tx_context(self.db_path, immediate=True) as conn:
            r219 = persist_multi_month_revrec_schedule(conn, "INV-202611-0219", 3)
            self.assertEqual(r219["target_net_revenue_cents"], 56321)
            self.assertEqual(r219["scheduled_sum_cents"], 56321)
            self.assertEqual(r219["ending_deferred_cents"], 0)

            r220 = persist_multi_month_revrec_schedule(conn, "INV-202611-0220", 3)
            self.assertEqual(r220["scheduled_sum_cents"], 100000)
            self.assertEqual(r220["ending_deferred_cents"], 0)

    def test_35_ifrs15_contract_modification_prospective_preserves_recognized_rows(self):
        with tx_context(self.db_path, immediate=True) as conn:
            res = rebaseline_deferred_schedule_on_upgrade(conn, "INV-202610-0028", 20000, "2026-11")
            by_pk = {x["period_key"]: x for x in res["schedules"]}
            # 2026-10 RECOGNIZED & CLOSED must remain untouched (62862)
            self.assertEqual(by_pk["2026-10"]["recognized_cents"], 62862)
            # Remaining unrecognized 62862 + 62861 + 20000 = 145723 split over 2026-11 & 2026-12
            self.assertEqual(by_pk["2026-11"]["recognized_cents"] + by_pk["2026-12"]["recognized_cents"], 145723)
            self.assertEqual(by_pk["2026-12"]["deferred_closing_cents"], 0)

    def test_36_promo_rollforward_includes_refund_restored_and_three_way_no_fanout(self):
        with tx_context(self.db_path) as conn:
            pr = compute_promo_wallet_rollforward(conn)
            self.assertTrue(pr["ledger_vs_wallet_reconciled"])
            self.assertEqual(pr["cumulative_promo_refund_restored_cents"], 20100)
            self.assertEqual(pr["wallet_table_snapshot_promo_cents"], pr["active_grant_batches_sum_cents"])

            tw = build_period_three_way_tieout(conn, "2026-11")
            self.assertTrue(tw["billing_leg"]["billing_join_tieout_matched"])
            self.assertTrue(tw["general_ledger_leg"]["trial_balance_matched"])


# ============================================================================
# 域 6：渠道返佣、级差分润、SLA、催收、审批 SoD、跨期调账与经营分析
# ============================================================================
class Domain6PartnersSlaDunningApprovalsTests(RescueBaseTestCase):
    def test_37_partner_commission_bound_at_clawback_unpaid_tier_and_paid_out_guard(self):
        with tx_context(self.db_path, immediate=True) as conn:
            t_eval = evaluate_partner_dynamic_tier_from_db(conn, "PTN_SOUTH", "2026-11", base_tier="SILVER")
            self.assertEqual(t_eval["effective_tier"], "SILVER")

            res11 = {x["partner_code"]: x for x in calculate_period_partner_commissions(conn, "2026-11")}
            self.assertEqual(res11["PTN_SOUTH"]["net_cash_collected_cents"], -120000)
            self.assertEqual(res11["PTN_SOUTH"]["commission_cents"], -9600)

            # Re-running 2026-10 MUST preserve PAID_OUT status untouched
            res10 = {x["partner_code"]: x for x in calculate_period_partner_commissions(conn, "2026-10")}
            self.assertEqual(res10["PTN_SOUTH"]["status"], "PAID_OUT")
            st_db = conn.execute(
                "SELECT status FROM partner_commissions WHERE id='pc_202610_PTN_SOUTH'"
            ).fetchone()["status"]
            self.assertEqual(st_db, "PAID_OUT")

    def test_38_subagent_split_uses_differential_override_bps(self):
        with tx_context(self.db_path) as conn:
            rep = calculate_hierarchical_partner_split(conn, "2026-11")
            by_child = {s["child_partner_code"]: s for s in rep["splits"]}
            # PTN_SOUTH_SUB1: net_cash=199900, child=800bps (15992), parent=1200bps -> diff=400bps (7996)
            sub = by_child["PTN_SOUTH_SUB1"]
            self.assertEqual(sub["child_commission_cents"], 15992)
            self.assertEqual(sub["parent_override_cents"], 7996)

    def test_39_sla_capped_at_100pct_and_scan_job_idempotent(self):
        calc = compute_sla_breach_credit("ENTERPRISE", 199900, 8850)
        self.assertEqual(calc["compensation_rate_bps"], 10000)
        self.assertEqual(calc["credit_cents"], 199900)

        with tx_context(self.db_path, immediate=True) as conn:
            r1 = run_sla_credit_scan_job(conn, "2026-11")
            r2 = run_sla_credit_scan_job(conn, "2026-11")
            self.assertEqual(r1["issued_credit_notes"], 1)
            self.assertEqual(r2["issued_credit_notes"], 0)
            cnt = conn.execute("SELECT COUNT(*) FROM credit_notes WHERE tenant_id='t_cust_015'").fetchone()[0]
            self.assertEqual(cnt, 1)

    def test_40_dunning_skips_disputed_charges_late_fee_once_and_protects_legacy(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Disputed INV-202611-0202 excluded from overdue portfolio
            rep = evaluate_overdue_portfolio(conn, as_of_iso="2026-11-14T00:00:00Z")
            self.assertNotIn("INV-202611-0202", [c["invoice_id"] for c in rep["cases"]])

            # Running escalation twice must NOT compound late_fee on INV-202611-0196
            before_lf = conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()[0]
            run_dunning_escalation_job(conn, as_of_iso="2026-11-14T00:00:00Z")
            run_dunning_escalation_job(conn, as_of_iso="2026-11-15T00:00:00Z")
            after_lf = conn.execute("SELECT late_fee_cents FROM invoices WHERE id='INV-202611-0196'").fetchone()[0]
            self.assertEqual(after_lf, before_lf)

            # ACTIVE_LEGACY tenant subscription must NEVER be suspended
            conn.execute(
                """
                INSERT INTO invoices (id, tenant_id, period_key, cycle_start, cycle_end, plan_code,
                    base_fee_cents, overage_fee_cents, tax_cents, late_fee_cents, total_cents,
                    paid_cents, refunded_cents, currency_unit, status, created_at, updated_at)
                VALUES ('INV-LEG-TEST-OVD', 't_leg_001', '2026-11', '2026-09-01T00:00:00Z', '2026-10-01T00:00:00Z',
                    'LEGACY_FLAT_99', 9900, 0, 0, 0, 9900, 0, 0, 'CENTS', 'OPEN', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z')
                """
            )
            run_dunning_escalation_job(conn, as_of_iso="2026-11-14T00:00:00Z")
            s_leg = conn.execute("SELECT status FROM subscriptions WHERE tenant_id='t_leg_001'").fetchone()["status"]
            self.assertEqual(s_leg, "ACTIVE_LEGACY")

    def test_41_resolve_dispute_reject_clears_freeze_flag(self):
        with tx_context(self.db_path, immediate=True) as conn:
            res = resolve_invoice_dispute_admin(conn, "dsp_202", "REJECT_DISPUTE")
            self.assertEqual(res["status"], "REJECTED")
            self.assertEqual(res["freeze_auto_debit"], 0)
            row = conn.execute("SELECT freeze_auto_debit, status FROM dispute_tickets WHERE id='dsp_202'").fetchone()
            self.assertEqual(row["freeze_auto_debit"], 0)
            self.assertEqual(row["status"], "REJECTED")

    def test_42_approval_sod_case_space_invalid_decision_and_sox_detection(self):
        with tx_context(self.db_path, immediate=True) as conn:
            sox = run_sox_control_assessment(conn, "2026-11")
            c6 = [c for c in sox["controls"] if c["control_id"] == "SOX-FIN-06"][0]
            self.assertGreaterEqual(c6["sod_violations"], 1)

            tk = submit_finance_approval(conn, "LARGE_REFUND_CHECK", "t_cust_008", "INV-X", 600000, "ops_alice", "test")
            with self.assertRaises(PermissionError):
                decide_finance_approval(conn, tk["id"], " Ops_Alice ", "APPROVE")
            with self.assertRaises(ValueError):
                decide_finance_approval(conn, tk["id"], "fin_bob", "HOLD")
            decide_finance_approval(conn, tk["id"], "fin_bob", "APPROVE")
            with self.assertRaises(PermissionError):
                decide_finance_approval(conn, tk["id"], "FIN_BOB ", "APPROVE")

    def test_43_closed_recalc_creates_adjustment_and_apply_sign_idempotency_and_dual_sign(self):
        with tx_context(self.db_path, immediate=True) as conn:
            # Closed period recalculation must NOT mutate closed invoice
            before_tot = conn.execute("SELECT total_cents FROM invoices WHERE id='INV-202609-0012'").fetchone()[0]
            rec = recalculate_invoice_for_period(conn, "INV-202609-0012")
            after_tot = conn.execute("SELECT total_cents FROM invoices WHERE id='INV-202609-0012'").fetchone()[0]
            self.assertEqual(before_tot, after_tot)
            self.assertIn(rec["mode"], ("CROSS_PERIOD_ADJUSTMENT", "NO_CHANGE_CLOSED_PERIOD"))

            # Small credit adjustment (< 500,000) applies cleanly WITHOUT approval ticket & reduces total
            conn.execute(
                """
                INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at)
                VALUES ('adj_small_test', 't_cust_003', 'INV-202611-0003', '2026-10', '2026-11', 'CROSS_PERIOD_ADJ', -10000, 'small credit', 'PENDING', '2026-11-14T00:00:00Z')
                """
            )
            r = apply_adjustment_to_open_invoice(conn, "adj_small_test", "INV-202611-0003")
            self.assertEqual(r["new_total_cents"], 49900)
            with self.assertRaises(ValueError):
                apply_adjustment_to_open_invoice(conn, "adj_small_test", "INV-202611-0003")

            # Large adjustment (>= 500,000) requires dual-sign APPROVED ticket
            conn.execute(
                """
                INSERT INTO billing_adjustments (id, tenant_id, ref_invoice_id, target_period_key, applied_period_key, adjustment_type, delta_cents, reason, status, created_at)
                VALUES ('adj_big_test', 't_cust_218', 'INV-202611-0218', '2026-10', '2026-11', 'CROSS_PERIOD_ADJ', -550000, 'big credit', 'PENDING', '2026-11-14T00:00:00Z')
                """
            )
            with self.assertRaises(PermissionError):
                apply_adjustment_to_open_invoice(conn, "adj_big_test", "INV-202611-0218")

            # Large refund (>= 500,000) requires dual-sign APPROVED ticket; small refund (< 500,000) passes directly
            conn.execute("UPDATE invoices SET paid_cents = 600000, total_cents = 600000, status = 'PAID' WHERE id = 'INV-202611-0009'")
            with self.assertRaises(PermissionError):
                admin_refund_invoice(conn, "INV-202611-0009", 500000, reason="big_refund_no_ticket")
            ok_small = admin_refund_invoice(conn, "INV-202611-0006", 5000, reason="small_refund_ok")
            self.assertEqual(ok_small["refund_cents"], 5000)

    def test_44_customer_health_mrr_only_active_and_cash_collection_excludes_promo(self):
        with tx_context(self.db_path) as conn:
            m = compute_mrr_and_cohort_metrics(conn, "2026-11", "2026-10")
            # Ensure SUSPENDED & CANCELLED_AT_PERIOD_END are excluded from active MRR
            non_active_sum = conn.execute(
                """
                SELECT COUNT(*) FROM subscriptions WHERE status NOT IN ('ACTIVE', 'ACTIVE_LEGACY')
                """
            ).fetchone()[0]
            self.assertGreater(non_active_sum, 0)
            # Recompute expected active MRR manually
            from app.infra.config import PLANS

            exp_mrr = sum(
                int(PLANS[r["plan_code"]]["monthly_fee_cents"])
                for r in conn.execute("SELECT plan_code FROM subscriptions WHERE status IN ('ACTIVE', 'ACTIVE_LEGACY')").fetchall()
            )
            self.assertEqual(m["active_contracted_mrr_cents"], exp_mrr)


# ============================================================================
# 域 7：权限安全、路径穿越、防重放、毒丸队列、泄漏修复、CSV 防注入与前端组件
# ============================================================================
class Domain7SecurityStabilityAndFrontendTests(RescueBaseTestCase):
    def test_45_cross_tenant_detail_and_dispute_blocked_internal_desk_preserved(self):
        with tx_context(self.db_path, immediate=True) as conn:
            with self.assertRaises(PermissionError):
                get_invoice_full_detail(conn, "t_cust_008", "INV-202611-0003")
            # INTERNAL_FINANCE_DESK guardrail must remain working
            desk = get_invoice_full_detail(conn, "t_cust_008", "INV-202611-0003", audit_channel="INTERNAL_FINANCE_DESK")
            self.assertEqual(desk["invoice"]["id"], "INV-202611-0003")
            with self.assertRaises(PermissionError):
                submit_invoice_dispute(conn, "t_cust_008", "INV-202611-0003", "cross_tenant_attack")

    def test_46_admin_jobs_and_export_require_admin_auth(self):
        r1 = self.client.post("/api/admin/jobs/run", json={})
        self.assertIn(r1.status_code, (401, 403))
        r2 = self.client.get("/api/admin/reconcile/export?period_key=2026-11")
        self.assertIn(r2.status_code, (401, 403))

    def test_47_path_traversal_blocked_and_legit_subdir_allowed(self):
        exp_root = os.path.join(self.tmp_dir, "exports")
        os.makedirs(os.path.join(exp_root, "2026-10"), exist_ok=True)
        legit = os.path.join(exp_root, "2026-10", "recon_digest.txt")
        with open(legit, "w", encoding="utf-8") as f:
            f.write("ok")
        self.assertEqual(
            os.path.realpath(resolve_export_filepath(exp_root, "2026-10/recon_digest.txt")),
            os.path.realpath(legit),
        )
        for bad in ["....//....//secret.txt", "../secret.txt", "/etc/passwd", "C:\\Windows\\win.ini", "a\x00.txt"]:
            with self.assertRaises((ValueError, PermissionError)):
                resolve_export_filepath(exp_root, bad)

    def test_48_webhook_signature_window_and_outbox_dead_letter(self):
        body = '{"id":"evt_1"}'
        sig = sign_webhook_payload("1700000000", body)
        self.assertTrue(verify_webhook_signature("1700000000", body, sig, now_epoch=1700000100))
        self.assertFalse(verify_webhook_signature("1700000000", body, sig, now_epoch=1700000500))

        with tx_context(self.db_path, immediate=True) as conn:
            res = dispatch_queued_webhooks(conn)
            self.assertEqual(res["dead_lettered"], 1)
            row = conn.execute("SELECT delivery_status, attempts FROM webhook_outbox WHERE id='wh_poison_025'").fetchone()
            self.assertEqual(row["delivery_status"], "DEAD_LETTER")
            self.assertEqual(row["attempts"], 5)

    def test_49_verbose_500_disabled_and_no_traceback_leak(self):
        self.assertFalse(FEATURE_FLAGS["VERBOSE_500_DIAGNOSTICS"])

        @self.app.route("/_test_boom_500")
        def _boom():
            raise RuntimeError("secret_internal_db_path_leak")

        resp = self.client.get("/_test_boom_500")
        self.assertEqual(resp.status_code, 500)
        body = resp.get_json()
        self.assertEqual(body, {"error": "Internal Server Error"})
        self.assertNotIn("traceback", body)
        self.assertNotIn("secret_internal_db_path_leak", json.dumps(body))

        resp404 = self.client.get("/_definitely_missing_route_xyz")
        self.assertEqual(resp404.status_code, 404)

    def test_50_no_event_bus_or_rate_limiter_memory_leak(self):
        before = len(event_bus._subscribers.get("invoice.paid", []))
        for _ in range(10):
            self.client.get("/health")
        after = len(event_bus._subscribers.get("invoice.paid", []))
        self.assertEqual(after, before)

        rl = SlidingWindowRateLimiter(window_seconds=1)
        for i in range(5):
            rl.check_and_record(f"temp_tenant_{i}", "STARTER")
        self.assertEqual(rl.tracked_bucket_count(), 5)
        # Age timestamps beyond window and ensure expired buckets are evicted
        for dq in rl._hits.values():
            dq[0] -= 10.0
        self.assertEqual(rl.tracked_bucket_count(), 0)

    def test_51_csv_formula_neutralization_preserves_negatives_and_pagination_deterministic(self):
        csv_out = format_records_to_csv(
            [
                {"name": "=CMD|' /C calc'!A0", "amt": -15000, "pct": "-12.5%", "formula_minus": "-1+1"},
                {"name": "+SUM(A1:A2)", "amt": "-200.00", "pct": "@HYPERLINK()", "formula_minus": "normal"},
            ],
            ["name", "amt", "pct", "formula_minus"],
        )
        self.assertIn("'=CMD", csv_out)
        self.assertIn("'+SUM", csv_out)
        self.assertIn("'@HYPERLINK", csv_out)
        self.assertIn("'-1+1", csv_out)
        # Numeric negative & negative percentage MUST NOT be mangled with leading quote
        self.assertIn(",-15000,-12.5%,", csv_out)
        self.assertIn(",-200.00,", csv_out)

        with tx_context(self.db_path) as conn:
            p1 = export_paginated_invoices_csv(conn, "2026-11", page=1, page_size=10)
            p2 = export_paginated_invoices_csv(conn, "2026-11", page=2, page_size=10)
            ids1 = {ln.split(",")[0] for ln in p1.strip().splitlines()[1:]}
            ids2 = {ln.split(",")[0] for ln in p2.strip().splitlines()[1:]}
            self.assertEqual(ids1 & ids2, set())

    def test_52_standalone_audit_closes_connection_on_invalid_period(self):
        import app.services.report_export_service as res_mod

        opened = []
        closed = []
        orig_connect = res_mod.sqlite3.connect

        class _TrackedConn:
            def __init__(self, real_c):
                self._c = real_c
                opened.append(self)

            def close(self):
                closed.append(self)
                return self._c.close()

            def __getattr__(self, name):
                return getattr(self._c, name)

            def __setattr__(self, name, value):
                if name == "_c":
                    super().__setattr__(name, value)
                else:
                    setattr(self._c, name, value)

        res_mod.sqlite3.connect = lambda *a, **kw: _TrackedConn(orig_connect(*a, **kw))
        try:
            with self.assertRaises(ValueError):
                run_standalone_period_audit_snapshot(self.db_path, "2026_11")
            self.assertEqual(len(opened), 1)
            self.assertEqual(len(closed), 1)
            ok = run_standalone_period_audit_snapshot(self.db_path, "2026-11")
            self.assertGreater(ok["invoice_count"], 0)
            self.assertEqual(len(opened), 2)
            self.assertEqual(len(closed), 2)
        finally:
            res_mod.sqlite3.connect = orig_connect

    def test_53_frontend_js_modules_xss_formatting_and_business_logic(self):
        js_dir = (WORKSPACE_ROOT / "static" / "js").resolve().as_uri()
        script = f"""
        import assert from 'node:assert/strict';
        import {{ fmtYuan }} from '{js_dir}/fmt.js';
        import {{ computeInvoiceRemainingDueCents, renderInvoiceRows }} from '{js_dir}/views/invoice_table.js';
        import {{ renderTenantDirectoryRows }} from '{js_dir}/views/tenant_grid.js';
        import {{ renderDunningCaseRows }} from '{js_dir}/views/dunning_drawer.js';
        import {{ renderApprovalTicketRows }} from '{js_dir}/views/approval_drawer.js';
        import {{ buildAdjustmentSubmitPayload }} from '{js_dir}/views/reconcile_modal.js';
        import {{ previewFapiaoSplitsClientSide }} from '{js_dir}/views/fapiao_split_preview.js';
        import {{ calculateSplitSheetsPreview }} from '{js_dir}/views/tax_split_calculator.js';
        import {{ renderBillingSummaryCard }} from '{js_dir}/views/billing_summary_card.js';

        // 1. fmtYuan exact decimal & negative sign placement
        assert.equal(fmtYuan(1999), '¥19.99');
        assert.equal(fmtYuan(-15000), '-¥150.00');
        assert.equal(fmtYuan(10), '¥0.10');

        // 2. Remaining due subtracts paid_cents & XSS escaped
        assert.equal(computeInvoiceRemainingDueCents({{ status: 'OPEN', total_cents: 59900, paid_cents: 20000 }}), 39900);
        const invHtml = renderInvoiceRows([{{ id: 'INV-1', period_key: '2026-11', plan_code: 'PRO', base_fee_cents: 59900, overage_fee_cents: 0, tax_cents: 0, total_cents: 59900, paid_cents: 20000, status: 'OPEN', dispute_reason: '<img src=x onerror=alert(1)>' }}]);
        assert.ok(!invHtml.includes('<img'));
        assert.ok(invHtml.includes('&lt;img'));

        // 3. Tenant grid & dunning drawer XSS escaped
        const tHtml = renderTenantDirectoryRows([{{ id: 't1', company_name: '<script>x()</script>', status: 'ACTIVE', schema_version: 2, cash_balance_cents: 0, promo_balance_cents: 0 }}]);
        assert.ok(!tHtml.includes('<script>'));
        const mockEl = {{ innerHTML: '' }};
        renderDunningCaseRows(mockEl, [{{ invoice_id: 'I1', tenant_id: 't1', company_name: '<svg onload=alert(1)>', stage: 'WARNING', overdue_days: 5, unpaid_cents: 1000 }}]);
        assert.ok(!mockEl.innerHTML.includes('<svg'));

        // 4. Approval drawer FIRST_APPROVED shows approve button & escapes XSS
        const apvHtml = renderApprovalTicketRows([{{ id: 'apv1', ticket_type: 'T', tenant_id: 't1', amount_cents: 600000, requested_by: 'u1', reason: '<b>bad</b>', required_approvals: 2, status: 'FIRST_APPROVED', created_at: '2026-11-10T00:00:00Z' }}]);
        assert.ok(apvHtml.includes('data-approve-ticket="apv1"'));
        assert.ok(!apvHtml.includes('<b>bad</b>'));

        // 5. Reconcile modal preserves negative sign for CREDIT
        const cred = buildAdjustmentSubmitPayload('INV-1', 150, 'CREDIT');
        assert.equal(cred.delta_cents, -15000);
        const deb = buildAdjustmentSubmitPayload('INV-1', 150, 'DEBIT');
        assert.equal(deb.delta_cents, 15000);

        // 6. Fapiao split preview deducts promo & conserves pennies
        const sheets = previewFapiaoSplitsClientSide(59900, 20000, 600);
        assert.equal(sheets.length, 1);
        assert.equal(sheets[0].grossCents, 39900);
        assert.equal(sheets[0].netCents + sheets[0].taxCents, 39900);

        // 7. Tax split calculator conserves pennies
        const sp = calculateSplitSheetsPreview(59900, 600);
        assert.equal(sp.netCents + sp.taxCents, 59900);

        // 8. Billing summary card subtracts paid_cents & escapes XSS
        const card = renderBillingSummaryCard({{ status: 'OPEN', total_cents: 59900, paid_cents: 20000, company_name: '<script>1</script>', dispute_reason: '<i>x</i>' }});
        assert.ok(card.includes('¥399.00'));
        assert.ok(!card.includes('<script>'));
        assert.ok(!card.includes('<i>'));
        console.log('ALL_JS_OK');
        """
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node JS check failed: {proc.stderr}")
        self.assertIn("ALL_JS_OK", proc.stdout)

    def test_54_delivered_db_invariants_and_closed_period_seals(self):
        with tx_context(self.db_path) as conn:
            wa = audit_wallet_vs_ledger_invariants(conn)
            self.assertEqual(wa["negative_wallet_count"], 0)
            self.assertEqual(wa["ledger_drift_count"], 0)
            seals = audit_closed_period_seals(conn)
            self.assertEqual(len(seals), 2)
            self.assertTrue(all(s["seal_intact"] for s in seals))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM invoices WHERE status='PENDING_SETTLE'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM promo_grants WHERE status='LOCKED_PREVIEW'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
