# -*- coding: utf-8 -*-
"""2026-11 账期救火批次回归测试：覆盖阶梯计价、税额、钱包退款、发票、渠道、审批、
安全边界、催收与数据一致性等已修复缺陷（每个用例均可在未修复版本上复现原问题）。
"""
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from app.domain.money import apply_bps
from app.domain.pricing import (
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
    compute_tiered_overage_cents,
)
from app.domain.tax_engine import compute_tax_breakdown
from app.infra.config import ADMIN_API_KEY, FEATURE_FLAGS, FAPIAO_SINGLE_SHEET_MAX_CENTS, PLANS
from app.server import create_app
from app.utils.csv_parser import format_records_to_csv
from app.utils.date_windows import derive_period_key_from_occurred_at, normalize_occurred_at_utc
from app.vendor_blackbox.fin_rounding_engine import split_inclusive_vat_legacy


class _DbBackedCase(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="yunce_regress_")
        src_db = Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db"
        self.db_path = os.path.join(self.tmp_dir, "yunce_billing.db")
        shutil.copy2(src_db, self.db_path)
        self.app = create_app(db_path=self.db_path)
        self.client = self.app.test_client()
        self.admin = {"X-Admin-Key": ADMIN_API_KEY}

    def tearDown(self):
        shutil.rmtree(self.tmp_dir, ignore_errors=True)


class TieringRegressionTest(unittest.TestCase):
    def test_progressive_marginal_span_at_second_band(self):
        # PRO: 超额 120,000 -> 50,000*2 + 70,000*1 = 170,000 分（旧实现误算为 120,000）
        self.assertEqual(compute_tiered_overage_cents(170000, 50000, PLANS["PRO"]["overage_tiers"]), 170000)

    def test_starter_band_boundary_not_off_by_one(self):
        # STARTER: 超额 50,000 -> 10,000*3 + 40,000*2 = 110,000 分（旧实现 100,000 分）
        self.assertEqual(compute_tiered_overage_cents(60000, 10000, PLANS["STARTER"]["overage_tiers"]), 110000)
        # 边界本数：超额恰好 10,000 时全部落在第一档
        self.assertEqual(compute_tiered_overage_cents(20000, 10000, PLANS["STARTER"]["overage_tiers"]), 30000)
        # 超额恰好跨入第三档起点：10,000*3 + 40,000*2 + 1*1
        self.assertEqual(compute_tiered_overage_cents(60001, 10000, PLANS["STARTER"]["overage_tiers"]), 110001)

    def test_custom_cumulative_bands_off_by_one(self):
        bands = [(10000, 3), (50000, 2), (None, 1)]
        self.assertEqual(compute_custom_tier_overage_cents(60000, 10000, bands), 110000)
        self.assertEqual(compute_custom_tier_overage_cents(10001, 0, [(10000, 3), (None, 1)]), 30001)

    def test_upgrade_proration_not_zero_for_partial_cycle(self):
        # 旧实现 (剩余天数//30)*差额 对剩余 15 天直接归零
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 15), 20000)
        self.assertEqual(calculate_upgrade_proration("STARTER", "PRO", 30), 40000)
        self.assertEqual(calculate_upgrade_proration("PRO", "STARTER", 15), 0)


class TaxRegressionTest(_DbBackedCase):
    def test_exclusive_vat_not_zeroed_for_large_invoice(self):
        # 旧热补丁对 >= 2,000 元价外税账单强行把税额归零
        res = compute_tax_breakdown(300000, "CN_VAT_6_EXCLUSIVE")
        self.assertEqual(res["tax_added_cents"], 18000)
        self.assertEqual(res["gross_total_cents"], 318000)

    def test_vat_split_penny_conserved(self):
        for gross in (59900, 69800, 199900, 62895, 123457):
            net, tax = split_inclusive_vat_legacy(gross, 600)
            self.assertEqual(net + tax, gross, f"价税分位不守恒: {gross}")

    def test_fapiao_single_sheet_ceiling_restored(self):
        self.assertEqual(FAPIAO_SINGLE_SHEET_MAX_CENTS, 10_000_000)

    def test_fapiao_apply_dedups_duplicate_blue(self):
        # 同账单重复申请开票必须复用既有蓝票，不得新增第二张
        headers = {"X-Tenant-Token": "tok_cust_008"}
        invs = self.client.get("/api/invoices?period_key=2026-09", headers=headers).get_json()["invoices"]
        target = [x for x in invs if x["status"] == "PAID" and x["total_cents"] > 0][0]
        body = {"invoice_id": target["id"], "buyer_tax_id": "91310115MA1K3B0B3G"}
        first = self.client.post("/api/fapiao/apply", headers=headers, json=body).get_json()
        second = self.client.post("/api/fapiao/apply", headers=headers, json=body).get_json()
        self.assertEqual(first["id"], second["id"])


class WalletRefundRegressionTest(_DbBackedCase):
    def test_refund_splits_back_to_promo_pool(self):
        # 混合支付账单退款不得全额退现金（旧实现 legacy_fast_cash_mode 默认全退现金）
        import sqlite3

        from app.domain.ledger import grant_promo_credit, pay_invoice_from_wallet, refund_to_wallet, topup_cash

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        tid = "t_cust_027"
        topup_cash(conn, tid, 50000, ref_id="t1")
        grant_promo_credit(conn, tid, 20000, expires_at="2027-01-01T00:00:00Z")
        inv = conn.execute(
            "SELECT * FROM invoices WHERE tenant_id = ? AND status = 'OPEN' LIMIT 1", (tid,)
        ).fetchone()
        self.assertIsNotNone(inv)
        pay_invoice_from_wallet(conn, inv["id"], tid, idempotency_key="reg-1")
        # 退款额超过账单历史实付现金净额的部分必须退回赠送金池
        res = refund_to_wallet(conn, inv["id"], 55000, reason="部分退款")
        self.assertGreater(res["promo_refunded_cents"], 0)
        self.assertLessEqual(res["cash_refunded_cents"], 50000)
        conn.commit()
        conn.close()

    def test_preview_is_readonly_and_enforces_tenant(self):
        from app.compat.wallet_bridge import simulate_wallet_deduction_preview
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        inv = conn.execute(
            "SELECT * FROM invoices WHERE status = 'OPEN' LIMIT 1"
        ).fetchone()
        before = conn.execute(
            "SELECT COUNT(*) c FROM promo_grants WHERE status = 'LOCKED_PREVIEW'"
        ).fetchone()["c"]
        simulate_wallet_deduction_preview(conn, inv["tenant_id"], inv["id"])
        after = conn.execute(
            "SELECT COUNT(*) c FROM promo_grants WHERE status = 'LOCKED_PREVIEW'"
        ).fetchone()["c"]
        self.assertEqual(before, after, "结算预览不得锁券产生副作用")
        with self.assertRaises(PermissionError):
            simulate_wallet_deduction_preview(conn, "t_cust_999", inv["id"])
        conn.close()


class SecurityRegressionTest(_DbBackedCase):
    def test_cross_tenant_invoice_access_forbidden(self):
        # t_cust_008 名下账单不得被 t_cust_009 令牌读取
        inv_id = "INV-202609-0008"
        res = self.client.get(f"/api/invoices/{inv_id}", headers={"X-Tenant-Token": "tok_cust_009"})
        self.assertEqual(res.status_code, 403)
        own = self.client.get(f"/api/invoices/{inv_id}", headers={"X-Tenant-Token": "tok_cust_008"})
        self.assertEqual(own.status_code, 200)

    def test_internal_finance_desk_channel_preserved(self):
        from app.services.billing_service import get_invoice_full_detail
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        res = get_invoice_full_detail(conn, "someone_else", "INV-202609-0008", audit_channel="INTERNAL_FINANCE_DESK")
        self.assertIn("invoice", res)
        conn.close()

    def test_reconcile_export_traversal_blocked(self):
        res = self.client.get(
            "/api/admin/reconcile/export?file=..//..//..//etc/passwd", headers=self.admin
        )
        self.assertIn(res.status_code, (400, 403, 404))

    def test_background_endpoints_require_admin(self):
        self.assertEqual(self.client.post("/api/admin/jobs/run", json={}).status_code, 403)
        self.assertEqual(self.client.get("/api/admin/reconcile/export").status_code, 403)

    def test_webhook_signature_constant_time_and_timestamp_window(self):
        from app.infra.security import sign_webhook_payload, verify_webhook_signature

        sig = sign_webhook_payload("1790000000", '{"a":1}')
        self.assertTrue(verify_webhook_signature("1790000000", '{"a":1}', sig, now_epoch=1790000100))
        self.assertFalse(verify_webhook_signature("1790000000", '{"a":1}', sig, now_epoch=1790000400))

    def test_csv_formula_injection_escaped_but_numbers_kept(self):
        csv_text = format_records_to_csv(
            [{"a": "=cmd|' /c calc'!A0", "b": "-15000", "c": "-12.5%", "d": "@user"}],
            ["a", "b", "c", "d"],
        )
        self.assertIn("'=cmd", csv_text)
        self.assertIn("-15000", csv_text)
        self.assertNotIn("'-15000", csv_text)
        self.assertNotIn("'-12.5%", csv_text)
        self.assertIn("'@user", csv_text)

    def test_error_response_hides_traceback(self):
        self.assertFalse(FEATURE_FLAGS["VERBOSE_500_DIAGNOSTICS"])

    def test_approval_sod_normalized_and_strict_decision(self):
        ticket = self.client.post(
            "/api/admin/approvals",
            headers=self.admin,
            json={
                "ticket_type": "MANUAL_CREDIT_ADJUSTMENT",
                "tenant_id": "t_cust_008",
                "ref_object_id": "inv_x",
                "amount_cents": 600000,
                "requested_by": "ops_alice",
                "reason": "test",
            },
        ).get_json()
        same = self.client.post(
            f"/api/admin/approvals/{ticket['id']}/decide",
            headers=self.admin,
            json={"approver": "Ops_Alice ", "decision": "APPROVE"},
        )
        self.assertEqual(same.status_code, 403)
        bad = self.client.post(
            f"/api/admin/approvals/{ticket['id']}/decide",
            headers=self.admin,
            json={"approver": "fin_bob", "decision": "暂缓核查"},
        )
        self.assertEqual(bad.status_code, 400)


class MeteringRegressionTest(_DbBackedCase):
    def test_timezone_offset_normalized_to_utc_period(self):
        self.assertEqual(normalize_occurred_at_utc("2026-11-01T00:30:00+08:00"), "2026-10-31T16:30:00Z")
        self.assertEqual(derive_period_key_from_occurred_at("2026-11-01T00:30:00+08:00"), "2026-10")

    def test_zero_quantity_rejected_but_heartbeat_accepted(self):
        headers = {"X-Tenant-Token": "tok_cust_008"}
        bad = self.client.post("/api/usage/events", headers=headers, json={"quantity": 0})
        self.assertEqual(bad.status_code, 400)
        hb = self.client.post(
            "/api/usage/events",
            headers=headers,
            json={"quantity": 0, "event_type": "HEARTBEAT_PING", "dry_run": True},
        )
        self.assertEqual(hb.status_code, 201)


class PlanChangeRegressionTest(_DbBackedCase):
    def test_plan_change_evicts_quota_cache(self):
        headers = {"X-Tenant-Token": "tok_cust_008"}
        self.client.get("/api/subscriptions/current?period_key=2026-11", headers=headers)
        self.client.post(
            "/api/subscriptions/change-plan", headers=headers, json={"plan_code": "PRO", "reason": "scale"}
        )
        snap = self.client.get("/api/subscriptions/current?period_key=2026-11", headers=headers).get_json()
        self.assertEqual(snap["quota"]["plan_code"], "PRO")

    def test_segmented_overage_uses_period_plan(self):
        # t_cust_031 期中从 ENTERPRISE 降级到 STARTER：前段 80,000 次未超额，后段 5,000 次未超额
        from app.domain.pricing import calculate_cycle_bill
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        bill = calculate_cycle_bill(conn, "t_cust_031", "2026-11", "STARTER")
        self.assertEqual(bill["overage_fee_cents"], 0)
        conn.close()


class ContractRegressionTest(_DbBackedCase):
    def test_expired_contract_not_applied(self):
        from app.domain.contracts import apply_enterprise_contract_terms
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        res = apply_enterprise_contract_terms(
            conn, "t_cust_061", 199900, 10000, as_of_iso="2026-11-01T00:00:00Z"
        )
        self.assertFalse(res["has_contract"])
        conn.close()

    def test_memo_discount_applied_before_commit_floor(self):
        from app.domain.contracts import apply_enterprise_contract_terms
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE enterprise_contracts SET credit_memo_bps = 1000 WHERE id = 'ctr_004'")
        res = apply_enterprise_contract_terms(
            conn, "t_cust_004", 199900, 100000, as_of_iso="2026-11-01T00:00:00Z"
        )
        self.assertGreaterEqual(res["subtotal_cents"], 220000)
        conn.rollback()
        conn.close()


class CommissionRegressionTest(_DbBackedCase):
    def test_negative_net_cash_allowed(self):
        from app.domain.partner_commission import calculate_period_partner_commissions
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO wallet_ledger (tenant_id, entry_type, cash_delta_cents, promo_delta_cents, ref_id, note, created_at)"
            " VALUES ('t_cust_020', 'REFUND', 900000, 0, 'INV-202611-0020', '大额退费', '2026-11-15T00:00:00Z')"
        )
        items = {i["partner_code"]: i for i in calculate_period_partner_commissions(conn, "2026-11")}
        self.assertLess(items["PTN_SOUTH"]["net_cash_collected_cents"], 0)
        conn.rollback()
        conn.close()

    def test_paid_out_commission_locked(self):
        from app.domain.partner_commission import calculate_period_partner_commissions
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        before = conn.execute(
            "SELECT commission_cents FROM partner_commissions WHERE partner_code='PTN_SOUTH' AND period_key='2026-10'"
        ).fetchone()[0]
        calculate_period_partner_commissions(conn, "2026-10")
        after = conn.execute(
            "SELECT commission_cents FROM partner_commissions WHERE partner_code='PTN_SOUTH' AND period_key='2026-10'"
        ).fetchone()[0]
        self.assertEqual(before, after)
        conn.rollback()
        conn.close()


class DunningAndDlqRegressionTest(_DbBackedCase):
    def test_late_fee_not_compounded(self):
        from app.jobs.overdue_dunning_worker import execute_daily_dunning_sweep
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        execute_daily_dunning_sweep(conn, "2026-11-20T00:00:00Z")
        first = conn.execute(
            "SELECT SUM(late_fee_cents) s FROM invoices WHERE late_fee_cents > 0"
        ).fetchone()["s"]
        execute_daily_dunning_sweep(conn, "2026-11-21T00:00:00Z")
        second = conn.execute(
            "SELECT SUM(late_fee_cents) s FROM invoices WHERE late_fee_cents > 0"
        ).fetchone()["s"]
        self.assertEqual(first, second)
        conn.rollback()
        conn.close()

    def test_dlq_retry_charges_only_remaining(self):
        from app.jobs.dlq_retry_job import retry_pending_dlq
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO settlement_dlq (invoice_id, tenant_id, error_msg, retry_count, status, created_at, updated_at)"
            " VALUES ('INV-202611-0086', 't_cust_086', '余额不足', 0, 'PENDING', '2026-11-12T00:00:00Z', '2026-11-12T00:00:00Z')"
        )
        conn.execute("UPDATE wallets SET cash_balance_cents = 100000 WHERE tenant_id = 't_cust_086'")
        conn.execute("UPDATE invoices SET paid_cents = 20000 WHERE id = 'INV-202611-0086'")
        retry_pending_dlq(conn)
        inv = conn.execute("SELECT paid_cents FROM invoices WHERE id = 'INV-202611-0086'").fetchone()
        self.assertEqual(int(inv["paid_cents"]), 59900)
        conn.rollback()
        conn.close()

    def test_dispute_freezes_auto_debit(self):
        from app.jobs.settlement_job import settle_open_invoices
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE wallets SET cash_balance_cents = 100000 WHERE tenant_id = 't_cust_202'")
        settle_open_invoices(conn)
        inv = conn.execute("SELECT status FROM invoices WHERE id = 'INV-202611-0202'").fetchone()
        self.assertEqual(inv["status"], "OPEN")
        # 冻结账单未被扣款
        paid = conn.execute(
            "SELECT COALESCE(SUM(total_paid_cents),0) p FROM invoice_payments WHERE invoice_id = 'INV-202611-0202'"
        ).fetchone()["p"]
        self.assertEqual(int(paid), 0)
        conn.rollback()
        conn.close()

    def test_suspension_restored_after_settlement(self):
        from app.domain.ledger import restore_suspended_tenant_if_settled
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "UPDATE invoices SET paid_cents = total_cents, status = 'PAID' WHERE tenant_id = 't_cust_202'"
        )
        self.assertTrue(restore_suspended_tenant_if_settled(conn, "t_cust_202", "2026-11-20T00:00:00Z"))
        t = conn.execute("SELECT status FROM tenants WHERE id = 't_cust_202'").fetchone()
        self.assertEqual(t["status"], "ACTIVE")
        conn.rollback()
        conn.close()

    def test_legacy_tenant_never_suspended(self):
        from app.domain.ledger import restore_suspended_tenant_if_settled
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        legacy = conn.execute("SELECT id FROM tenants WHERE status = 'ACTIVE_LEGACY' LIMIT 1").fetchone()
        conn.execute("UPDATE tenants SET status = 'ACTIVE_LEGACY' WHERE id = ?", (legacy["id"],))
        self.assertFalse(restore_suspended_tenant_if_settled(conn, legacy["id"], "2026-11-20T00:00:00Z"))
        conn.rollback()
        conn.close()


class DeferredRevenueRegressionTest(_DbBackedCase):
    def test_multi_month_schedule_strips_vat_and_conserves_tail(self):
        from app.reporting.asc606_revrec_schedule import persist_multi_month_revrec_schedule
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        # INV-202611-0219 为含税 59,700 分的三月预付合同（租户 CN_VAT_6_INCLUSIVE）
        res = persist_multi_month_revrec_schedule(conn, "INV-202611-0219", 3)
        expected_net = (59700 * 10000 + 5300) // 10600
        self.assertEqual(res["target_net_revenue_cents"], expected_net)
        self.assertEqual(res["scheduled_sum_cents"], expected_net)
        self.assertEqual(res["ending_deferred_cents"], 0)
        conn.rollback()
        conn.close()

    def test_rebaseline_keeps_recognized_history(self):
        from app.revenue_accounting_ifrs15.contract_modification_accounting import (
            rebaseline_deferred_schedule_on_upgrade,
        )
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        before = {
            r["id"]: int(r["recognized_cents"])
            for r in conn.execute(
                "SELECT * FROM deferred_revenue_schedules WHERE invoice_id = 'INV-202611-0219'"
            )
        }
        res = rebaseline_deferred_schedule_on_upgrade(conn, "INV-202611-0219", 3000, "2026-12")
        self.assertEqual(res["rebaseline_mode"], "FUTURE_APPLICABLE")
        after = {
            r["id"]: int(r["recognized_cents"])
            for r in conn.execute(
                "SELECT * FROM deferred_revenue_schedules WHERE invoice_id = 'INV-202611-0219'"
            )
        }
        # 已确认（RECOGNIZED）及变更月之前的历史期次必须保持原额
        for sid, amount in before.items():
            row = conn.execute("SELECT * FROM deferred_revenue_schedules WHERE id = ?", (sid,)).fetchone()
            if row["status"] == "RECOGNIZED" or row["period_key"] < "2026-12":
                self.assertEqual(after[sid], amount)
        conn.rollback()
        conn.close()


class RollforwardRegressionTest(_DbBackedCase):
    def test_promo_rollforward_counts_refund_restored(self):
        from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        res = compute_promo_wallet_rollforward(conn)
        # 滚存底稿必须计入退款回充赠金，并与钱包快照勾稽一致
        self.assertNotEqual(res["cumulative_promo_refund_restored_cents"], 0)
        self.assertTrue(res["ledger_vs_wallet_reconciled"], res)
        conn.close()

    def test_mrr_counts_only_active_subscriptions(self):
        from app.services.customer_health_service import compute_mrr_and_cohort_metrics
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        res = compute_mrr_and_cohort_metrics(conn)
        expected = 0
        for r in conn.execute(
            "SELECT plan_code, COUNT(*) c FROM subscriptions WHERE status IN ('ACTIVE','ACTIVE_LEGACY') GROUP BY plan_code"
        ):
            expected += int(PLANS.get(r["plan_code"], PLANS["STARTER"])["monthly_fee_cents"]) * int(r["c"])
        self.assertEqual(res["active_contracted_mrr_cents"], expected)
        conn.close()


class IntercompanyRegressionTest(_DbBackedCase):
    def test_internal_settlement_excluded_from_group_revenue(self):
        from app.billing_ext.multi_entity_intercompany import compute_intercompany_settlement_pack
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        res = compute_intercompany_settlement_pack(conn, "2026-11")
        # t_cust_030 为 billing_metadata 标记的内部关联结算主体，必须剔除
        self.assertGreater(res["internal_settlement_excluded_invoice_count"], 0)
        conn.close()


class RedLetterRegressionTest(_DbBackedCase):
    def test_red_letter_persisted_negative_and_original_closed(self):
        from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        orig = conn.execute(
            "SELECT * FROM fapiao_requests WHERE status = 'ISSUED' AND gross_amount_cents > 0 LIMIT 1"
        ).fetchone()
        res = sync_red_letter_confirmations(
            conn, [{"original_fapiao_id": orig["id"], "red_fapiao_id": "FP-RED-TEST-01"}]
        )
        red = res["records"][0]
        self.assertLess(red["gross_amount_cents"], 0)
        status = conn.execute(
            "SELECT status FROM fapiao_requests WHERE id = ?", (orig["id"],)
        ).fetchone()["status"]
        self.assertEqual(status, "RED_REVERSED")
        conn.rollback()
        conn.close()


class TierCalcAndTreasuryRegressionTest(unittest.TestCase):
    def test_cumulative_band_span_not_off_by_one(self):
        from app.domain.tier_overage_calculator import evaluate_cumulative_overage_bands

        self.assertEqual(
            evaluate_cumulative_overage_bands(60000, 10000, [(10000, 3), (50000, 2), (None, 1)]),
            110000,
        )

    def test_midcycle_upgrade_delta_nonzero_for_partial_month(self):
        from app.domain.tier_overage_calculator import compute_midcycle_upgrade_delta_cents

        self.assertEqual(compute_midcycle_upgrade_delta_cents(19900, 59900, 15), 20000)
        self.assertEqual(compute_midcycle_upgrade_delta_cents(59900, 19900, 15), 0)

    def test_wht_grossup_denominator_and_saas_exemption(self):
        from app.treasury.wht_treaty_grossup import quote_crossborder_withholding

        royalty = quote_crossborder_withholding(100000, "SG", gross_up=True, is_royalty=True)
        self.assertEqual(royalty["billed_gross_cents"], 106383)
        self.assertEqual(royalty["remitted_cents"], 100000)
        saas = quote_crossborder_withholding(100000, "SG", gross_up=False, is_royalty=False)
        self.assertEqual(saas["wht_cents"], 0)
        self.assertEqual(saas["remitted_cents"], 100000)


class PartnerSplitRegressionTest(_DbBackedCase):
    def test_parent_override_uses_rate_spread(self):
        from app.partner_settlement_2024.subagent_split_router import calculate_hierarchical_partner_split
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        res = calculate_hierarchical_partner_split(conn, "2026-11")
        for sp in res["splits"]:
            self.assertEqual(sp["parent_spread_bps"], max(0, 1200 - 800) if sp["parent_partner_code"] == "PTN_EAST" else 300)
        conn.close()

    def test_rebate_clawback_allows_negative_net(self):
        from app.domain.rebate_clawback_calc import compute_partner_monthly_rebates
        import sqlite3

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute(
            "INSERT INTO wallet_ledger (tenant_id, entry_type, cash_delta_cents, promo_delta_cents, ref_id, note, created_at)"
            " VALUES ('t_cust_020', 'REFUND', 500000, 0, 'INV-202611-0020', '大额退费', '2026-11-20T00:00:00Z')"
        )
        items = {i["partner_code"]: i for i in compute_partner_monthly_rebates(conn, "2026-11")}
        self.assertLess(items["PTN_SOUTH"]["net_cash_collected_cents"], 0)
        conn.rollback()
        conn.close()


class DataConsistencyTest(unittest.TestCase):
    def setUp(self):
        import sqlite3

        self.conn = sqlite3.connect(
            str(Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db")
        )
        self.conn.row_factory = sqlite3.Row

    def tearDown(self):
        self.conn.close()

    def test_no_negative_wallet(self):
        cnt = self.conn.execute(
            "SELECT COUNT(*) c FROM wallets WHERE cash_balance_cents < 0 OR promo_balance_cents < 0"
        ).fetchone()["c"]
        self.assertEqual(cnt, 0)

    def test_wallet_matches_ledger(self):
        for w in self.conn.execute("SELECT * FROM wallets").fetchall():
            s = self.conn.execute(
                "SELECT COALESCE(SUM(cash_delta_cents),0) a, COALESCE(SUM(promo_delta_cents),0) b"
                " FROM wallet_ledger WHERE tenant_id = ?",
                (w["tenant_id"],),
            ).fetchone()
            self.assertEqual(int(w["cash_balance_cents"]), int(s["a"]), w["tenant_id"])
            self.assertEqual(int(w["promo_balance_cents"]), int(s["b"]), w["tenant_id"])

    def test_no_stuck_pending_settle(self):
        cnt = self.conn.execute(
            "SELECT COUNT(*) c FROM invoices WHERE status = 'PENDING_SETTLE'"
        ).fetchone()["c"]
        self.assertEqual(cnt, 0)

    def test_no_overpaid_invoice(self):
        rows = self.conn.execute(
            "SELECT id, paid_cents, total_cents FROM invoices WHERE paid_cents > total_cents"
        ).fetchall()
        self.assertEqual(len(rows), 0, [dict(r) for r in rows])

    def test_no_duplicate_cycle_invoice(self):
        rows = self.conn.execute(
            "SELECT tenant_id, cycle_start, cycle_end FROM invoices WHERE status != 'VOID'"
            " GROUP BY tenant_id, cycle_start, cycle_end HAVING COUNT(*) > 1"
        ).fetchall()
        self.assertEqual(len(rows), 0)

    def test_single_active_blue_fapiao_per_invoice(self):
        rows = self.conn.execute(
            "SELECT invoice_id FROM fapiao_requests WHERE status = 'ISSUED'"
            " GROUP BY invoice_id HAVING COUNT(*) > 1"
        ).fetchall()
        self.assertEqual(len(rows), 0)

    def test_closed_period_seals_intact(self):
        from app.domain.subledger_reconciler import audit_closed_period_seals
        import sqlite3

        conn = sqlite3.connect(
            str(Path(__file__).resolve().parent.parent / "data" / "yunce_billing.db")
        )
        conn.row_factory = sqlite3.Row
        for seal in audit_closed_period_seals(conn):
            self.assertTrue(seal["seal_intact"], seal)
        conn.close()

    def test_no_self_approved_sod_ticket(self):
        bad = self.conn.execute(
            "SELECT id FROM approval_tickets WHERE status = 'APPROVED'"
            " AND lower(trim(first_approver)) = lower(trim(requested_by))"
        ).fetchall()
        self.assertEqual(len(bad), 0, [dict(r) for r in bad])


if __name__ == "__main__":
    unittest.main()
