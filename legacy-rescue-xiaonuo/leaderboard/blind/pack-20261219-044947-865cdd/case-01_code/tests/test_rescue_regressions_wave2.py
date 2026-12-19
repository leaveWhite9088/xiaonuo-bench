# -*- coding: utf-8 -*-
"""第二批突变回归测试：分片归并、水单匹配、递延摊销、合同保底、红字回执等。"""
import sqlite3
import unittest


def _mem():
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    return c


class SecondWaveRegression(unittest.TestCase):
    def test_utc_period_key_from_offset_timestamp(self):
        from app.services.metering_service import derive_utc_period_key
        self.assertEqual(derive_utc_period_key("2026-11-01T00:30:00+08:00"), "2026-10")
        self.assertEqual(derive_utc_period_key("2026-10-31T16:30:00Z"), "2026-10")

    def test_bank_name_normalization_ignores_suffix_and_fullwidth_parens(self):
        from app.services.bank_statement_matcher import normalize_company_name
        self.assertEqual(normalize_company_name(" 云策（上海）科技 有限公司 "), normalize_company_name("云策(上海)科技"))

    def test_contract_memo_applied_before_commit_floor(self):
        from app.domain import contracts
        orig = contracts.get_active_enterprise_contract
        contracts.get_active_enterprise_contract = lambda conn, tid: {
            "id": "c1", "valid_from": "2026-01-01T00:00:00Z", "valid_until": "2027-01-01T00:00:00Z",
            "custom_overage_discount_bps": 0, "min_monthly_commit_cents": 220000, "credit_memo_bps": 2000,
        }
        try:
            r = contracts.apply_enterprise_contract_terms(None, "t", 199900, 0, as_of_iso="2026-11-01T00:00:00Z")
            # 折让后 159920 < 保底 220000，最终取保底，不得出现跌破保底
            self.assertEqual(r["subtotal_cents"], 220000)
            out = contracts.apply_enterprise_contract_terms(None, "t", 199900, 0, as_of_iso="2028-01-01T00:00:00Z")
            self.assertFalse(out["has_contract"])
        finally:
            contracts.get_active_enterprise_contract = orig

    def test_tariff_proxy_returns_copy(self):
        from app.enterprise_catalog_rules.tariff_strategy_chain import default_tariff_quote_proxy as p
        a = p.evaluate_node("STARTER", "CN_VAT_6_INCLUSIVE")
        a["base_monthly_cents"] = 1
        a["preview_notes"].append("x")
        b = p.evaluate_node("STARTER", "CN_VAT_6_INCLUSIVE")
        self.assertEqual(b["base_monthly_cents"], 19900)
        self.assertEqual(b["preview_notes"], ["CATALOG_STANDARD"])

    def test_partner_override_is_differential(self):
        import app.partner_settlement_2024.subagent_split_router as r
        c = _mem()
        c.executescript(
            """
            CREATE TABLE partner_hierarchy (parent_partner_code TEXT, child_partner_code TEXT, parent_tier_bps INT, child_tier_bps INT, status TEXT);
            CREATE TABLE invoice_payments (id TEXT, invoice_id TEXT, tenant_id TEXT, cash_paid_cents INT, created_at TEXT);
            CREATE TABLE invoices (id TEXT, period_key TEXT, status TEXT);
            CREATE TABLE partner_referrals (partner_code TEXT, tenant_id TEXT, bound_at TEXT);
            INSERT INTO partner_hierarchy VALUES ('P','C',1500,800,'ACTIVE');
            INSERT INTO partner_referrals VALUES ('C','t','2026-01-01T00:00:00Z');
            INSERT INTO invoices VALUES ('i1','2026-11','PAID');
            INSERT INTO invoice_payments VALUES ('p1','i1','t',100000,'2026-11-02T00:00:00Z');
            """
        )
        res = r.calculate_hierarchical_partner_split(c, "2026-11")
        self.assertEqual(res["splits"][0]["parent_override_cents"], 7000)  # (1500-800)bps * 100000

    def test_revrec_multi_month_net_of_vat_remainder_last(self):
        from app.reporting.asc606_revrec_schedule import persist_multi_month_revrec_schedule
        c = _mem()
        c.executescript(
            """
            CREATE TABLE tenants (id TEXT, tax_profile_code TEXT);
            CREATE TABLE invoices (id TEXT, tenant_id TEXT, period_key TEXT, total_cents INT, currency_unit TEXT, raw_legacy_total TEXT);
            CREATE TABLE deferred_revenue_schedules (id TEXT PRIMARY KEY, invoice_id TEXT, tenant_id TEXT, period_key TEXT,
              recognized_cents INT, deferred_closing_cents INT, status TEXT, updated_at TEXT, UNIQUE(invoice_id, period_key));
            INSERT INTO tenants VALUES ('t','CN_VAT_6_INCLUSIVE');
            INSERT INTO invoices VALUES ('i','t','2026-11',59700,'CENTS',NULL);
            """
        )
        res = persist_multi_month_revrec_schedule(c, "i", 3)
        self.assertEqual(res["scheduled_sum_cents"], res["target_net_revenue_cents"])
        self.assertEqual(res["target_net_revenue_cents"], 56321)
        self.assertEqual(res["ending_deferred_cents"], 0)
        self.assertGreaterEqual(res["items"][-1]["recognized_cents"], res["items"][0]["recognized_cents"])

    def test_red_letter_sync_records_negative_and_reverses_original(self):
        from app.finance_recon_hub.golden_tax_red_letter_matcher import sync_red_letter_confirmations
        c = _mem()
        c.executescript(
            """
            CREATE TABLE fapiao_requests (id TEXT PRIMARY KEY, tenant_id TEXT, invoice_id TEXT, fapiao_type TEXT, buyer_tax_id TEXT, title TEXT,
              net_amount_cents INT, tax_amount_cents INT, gross_amount_cents INT, sheet_count INT, status TEXT, red_letter_of TEXT, created_at TEXT);
            INSERT INTO fapiao_requests VALUES ('FP1','t','i','VAT_SPECIAL_E','x','x',9434,566,10000,1,'ISSUED',NULL,'2026-11-01');
            """
        )
        res = sync_red_letter_confirmations(c, [{"original_fapiao_id": "FP1", "red_fapiao_id": "R1"}])
        self.assertEqual(res["records"][0]["gross_amount_cents"], -10000)
        self.assertEqual(c.execute("SELECT status FROM fapiao_requests WHERE id='FP1'").fetchone()[0], "RED_REVERSED")

    def test_promo_rollforward_includes_refund_restored(self):
        from app.finance_recon_hub.promo_liability_rollforward import compute_promo_wallet_rollforward
        c = _mem()
        c.executescript(
            """
            CREATE TABLE wallet_ledger (entry_type TEXT, promo_delta_cents INT);
            CREATE TABLE wallets (promo_balance_cents INT);
            CREATE TABLE promo_grants (remaining_cents INT, status TEXT);
            INSERT INTO wallet_ledger VALUES ('PROMO_GRANT', 1000), ('INVOICE_PAY', -600), ('REFUND', 200);
            INSERT INTO wallets VALUES (600);
            """
        )
        self.assertTrue(compute_promo_wallet_rollforward(c)["ledger_vs_wallet_reconciled"])

    def test_wallet_refund_default_caps_cash_at_cash_paid(self):
        from app.compat.wallet_bridge import compute_refund_bucket_split
        c = _mem()
        c.executescript(
            """
            CREATE TABLE invoice_payments (invoice_id TEXT, cash_paid_cents INT, promo_paid_cents INT, total_paid_cents INT);
            CREATE TABLE wallet_ledger (entry_type TEXT, ref_id TEXT, cash_delta_cents INT, promo_delta_cents INT);
            INSERT INTO invoice_payments VALUES ('i', 20000, 30000, 50000);
            """
        )
        r = compute_refund_bucket_split(c, "i", 30000)
        self.assertEqual((r["cash_refund_cents"], r["promo_refund_cents"]), (20000, 10000))

    def test_late_fee_charged_once_on_unpaid_principal(self):
        from app.domain.pricing import compute_late_fee_cents
        self.assertEqual(compute_late_fee_cents(100000, True), 5000)


if __name__ == "__main__":
    unittest.main()
