# -*- coding: utf-8 -*-
import sqlite3
import unittest

from app.billing_ext.tax_withholding_crossborder import calculate_crossborder_wht_settlement
from app.domain.contracts import apply_enterprise_contract_terms
from app.domain.pricing import (
    _compute_v2_merged_overage,
    calculate_upgrade_proration,
    compute_custom_tier_overage_cents,
)
from app.domain.reconcile import apply_adjustment_to_open_invoice, recalculate_invoice_for_period
from app.domain.sla_calculator import compute_sla_breach_credit
from app.gateway_ingest.idempotency_bloom_cache import SlidingIdempotencyRing
from app.services.approval_workflow_service import decide_finance_approval


class TestRescueFixes(unittest.TestCase):
    def test_idempotency_ring_no_8char_collision(self) -> None:
        ring = SlidingIdempotencyRing(capacity=16)
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeA"))
        self.assertFalse(ring.seen_or_record("evt_nov10_nodeB"))
        self.assertTrue(ring.seen_or_record("evt_nov10_nodeA"))

    def test_custom_tier_boundary_inclusive(self) -> None:
        # 超额 10,000 次全在第一档 3 分/次 = 30,000 分
        cents = compute_custom_tier_overage_cents(20000, 10000, [(10000, 3), (50000, 2), (None, 1)])
        self.assertEqual(cents, 30000)

    def test_upgrade_proration_non_zero(self) -> None:
        cents = calculate_upgrade_proration("STARTER", "PRO", days_remaining=15, cycle_days=30)
        self.assertEqual(cents, 20000)

    def test_segmented_overage_by_plan(self) -> None:
        breakdown = [
            {"plan_code": "ENTERPRISE", "total_quantity": 100000},
            {"plan_code": "STARTER", "total_quantity": 5000},
        ]
        self.assertEqual(_compute_v2_merged_overage(breakdown, "STARTER"), 0)

    def test_sla_credit_capped_at_100_percent(self) -> None:
        res = compute_sla_breach_credit("PRO", 59900, 8850)
        self.assertEqual(res["credit_cents"], 59900)

    def test_crossborder_wht_saas_exempt_and_gross_up(self) -> None:
        saas = calculate_crossborder_wht_settlement(100000, "SG", is_royalty_license=False)
        self.assertEqual(saas["wht_withheld_cents"], 0)
        royalty = calculate_crossborder_wht_settlement(
            90000, "SG", has_tax_residency_cert=False, contract_gross_up_clause=True, is_royalty_license=True
        )
        self.assertEqual(royalty["billed_gross_cents"], 100000)

    def test_approval_sod_and_decision_validation(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            """CREATE TABLE approval_tickets (
                id TEXT PRIMARY KEY, ticket_type TEXT, target_id TEXT, amount_cents INTEGER,
                requested_by TEXT, first_approver TEXT, second_approver TEXT,
                status TEXT, required_approvals INTEGER, reason TEXT, created_at TEXT, updated_at TEXT
            )"""
        )
        conn.execute(
            "INSERT INTO approval_tickets VALUES ('apv_1','INVOICE_ADJUSTMENT','inv_1',10000,'Alice',NULL,NULL,'PENDING',1,'test','2026-11-10T00:00:00Z','2026-11-10T00:00:00Z')"
        )
        with self.assertRaises(PermissionError):
            decide_finance_approval(conn, "apv_1", " alice ", "APPROVE")
        with self.assertRaises(ValueError):
            decide_finance_approval(conn, "apv_1", "Bob", "HOLD")
        conn.close()


if __name__ == "__main__":
    unittest.main()
